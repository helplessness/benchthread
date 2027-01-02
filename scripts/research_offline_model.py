"""Optional acceptance gateway for a local Idefics3 or Qwen2 text checkpoint.

Run only in the isolated test environment. No model or network downloads.
Binding is loopback only and request text isn't logged.
"""
import argparse
import hashlib
import json
import os
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
import torch
from transformers import AutoTokenizer, Idefics3ForConditionalGeneration, Qwen2ForCausalLM

MODEL = "offline-smolvlm"


def serve(checkpoint, scratch, *, provider=MODEL):
    torch.set_num_threads(2)
    tokenizer = AutoTokenizer.from_pretrained(checkpoint, local_files_only=True, trust_remote_code=False)
    text_only = provider == "offline-qwen2"
    model_cls = Qwen2ForCausalLM if text_only else Idefics3ForConditionalGeneration
    model = model_cls.from_pretrained(
        checkpoint, local_files_only=True, use_safetensors=True, dtype=torch.float32,
        attn_implementation="sdpa" if text_only else "eager").eval()
    config = model.config if text_only else model.config.text_config
    token = secrets.token_urlsafe(32)
    model_file = checkpoint / "model.safetensors"
    with model_file.open("rb") as stream:
        weights = hashlib.file_digest(stream, "sha256").hexdigest()

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions" or not secrets.compare_digest(
                    self.headers.get("Authorization", ""), "Bearer " + token):
                return self.send_error(403)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length < 2000000:
                return self.send_error(400)
            request = json.loads(self.rfile.read(length))
            limit = min(512, request.get("max_tokens") or 64)
            if not request.get("messages") or request.get("model") != provider or limit < 1:
                return self.send_error(400)
            messages = []
            for row in request["messages"]:
                text = str(row.get("content") or "")
                messages.append({"role": row["role"], "content": text if text_only else [{"type": "text", "text": text}]})
            prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            if "NEVER_EXPORT" in prompt:
                return self.send_error(403)
            ids = tokenizer(prompt, return_tensors="pt", add_special_tokens=False).input_ids
            if ids.shape[1] + limit > config.max_position_embeddings:
                return self.send_error(400, "context limit exceeded")
            start = time.monotonic()
            # Optional, test-only finite vocabulary for the public multiple-choice tasks.
            # Every arm sees the same choices. The gateway never sees the rubric or answer.
            choices = request.get("research_choices", "")
            if choices not in ("", "XYZN", "ABCDN"):
                return self.send_error(400)
            with torch.inference_mode():
                if choices:
                    candidate = [tokenizer.encode(" "+key, add_special_tokens=False) for key in choices]
                    if not all(len(tokens)==1 for tokens in candidate):
                        return self.send_error(400)
                    allowed = torch.tensor([tokens[0] for tokens in candidate])
                    extra = dict(logits_to_keep=1) if text_only else {}
                    logits = model(input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=False, **extra).logits
                    best = allowed[logits[0,-1,allowed].argmax()].view(1,1)
                    generated = torch.cat([ids,best],dim=1)
                else:
                    generated = model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), max_new_tokens=limit,
                                               do_sample=False, pad_token_id=tokenizer.eos_token_id)
            answer = tokenizer.decode(generated[0, ids.shape[1]:], skip_special_tokens=True)
            usage = dict(prompt_tokens=ids.shape[1], completion_tokens=generated.shape[1]-ids.shape[1],
                         total_tokens=generated.shape[1])
            finish = ("length" if not choices and usage["completion_tokens"] >= limit
                      and generated[0,-1].item()!=tokenizer.eos_token_id else "stop")
            row = dict(usage=usage, model=provider, permitted_marker="LAB_APPROVED" in prompt,
                       tools=bool(request.get("tools")), max_tokens=limit, characters=len(answer),
                       constrained=choices, finish_reason=finish,
                       inference_seconds=round(time.monotonic()-start, 3))
            with (scratch / "inference.jsonl").open("a") as log:
                print(json.dumps(row), file=log)
            reply = dict(id="offline-" + secrets.token_hex(6), object="chat.completion", created=int(time.time()),
                         model=provider, usage=usage, choices=[dict(index=0, finish_reason=finish,
                         message={"role": "assistant", "content": answer})])
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    with HTTPServer(("127.0.0.1", 0), Gateway) as server:
        config_path = scratch / "gateway.json"
        with config_path.open("x") as f:
            config_path.chmod(0o600)
            json.dump(dict(url=f"http://127.0.0.1:{server.server_port}/v1", token=token,
                           checkpoint=checkpoint.name, weights=weights, model=provider), f)
        try:
            server.serve_forever()
        finally:
            config_path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--model", choices=(MODEL, "offline-qwen2"), default=MODEL)
    args = parser.parse_args()
    serve(args.checkpoint.resolve(strict=True), args.scratch, provider=args.model)
