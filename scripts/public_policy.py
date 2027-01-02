"""Public distribution rules. Keep sample approvals separate from runtime packaging."""

from __future__ import annotations

import ast
import hashlib
import re

# Reviewed public commits predating the release check in d595fd79. The same
# imports existed at 296216c0 and f7b7959d. The GUI validation case used a
# synthetic alphabet-and-digits string. All were removed by 68f991b4.
# (full commit, path) -> (file SHA-256, single finding, line). Git history only.
REVIEWED_HISTORY = {
    ("009789237d769a556ffa9b9fa4df2abc1c9b0079", "tcode_agent/mcp/_proxy.py"):
        ("950271f1221f2ab39060a1c827f6fe3403f51939d59a98601e894dcb0788d3c6", "private-round-import", 0),
    ("3c7e9df274c97f51830228894c902322f36a973f", "tcode_agent/mcp/_proxy.py"):
        ("8d0e5d0f99f8a1558ff344075333f49b52e12b9511ffe97e0a86fd191245b215", "private-round-import", 0),
    ("cfaa01a2f5a3ccb80622197ce89d695da9f00dcd", "tcode_agent/mcp/_proxy.py"):
        ("680df9b3421198c7cb06a059888ce9e56c57cc77a46bad6313bce7829461a65c", "private-round-import", 0),
    ("009789237d769a556ffa9b9fa4df2abc1c9b0079", "tcode_agent/server/chat_socket.py"):
        ("fcae54afd79a5019f12e4e67d9527039fc16a575d5ac53b86f84b84be4f15bb0", "private-round-import", 0),
    ("3c7e9df274c97f51830228894c902322f36a973f", "tcode_agent/server/chat_socket.py"):
        ("f64b38f985f6401a54285251cfd2887b6e2064ec54f129254a54255de0d8ec22", "private-round-import", 0),
    ("6124a4a44fb5fa26c20f3665eed2f1bcba667c65", "tcode_agent/server/chat_socket.py"):
        ("05131ada2afd3014ce5aa4f5c0eadc0b8dc594f87b6a21cb949b0862e2645f02", "private-round-import", 0),
    ("65cfa1f7c7e651c3d1983c10d033136ee70850db", "tcode_agent/server/chat_socket.py"):
        ("2c777fce5754dedea3187ec9abe4aa6d8e7efdb5ec9ac75531b348dc1a6cd013", "private-round-import", 0),
    ("b5f2f2d5edb3be78460b8f1828d18585fb034e54", "tcode_agent/server/chat_socket.py"):
        ("5e987dbe526b9b85db76e4ccee18135850778a50a4ce5577f882151d8fee0816", "private-round-import", 0),
    ("b5fa5977e859442098663e313fcdfec0ea02aa54", "tcode_agent/server/chat_socket.py"):
        ("5594ef27c4e13fb587efcdc18a30ff621fb7ba01532c86b9aaf136083a760c3d", "private-round-import", 0),
    ("bf3b279a3df9913ad76a8511454a46873990cc6e", "tcode_agent/server/chat_socket.py"):
        ("1c290679d158d8fa52c478d15e6490bd2ca0adc5da52bcd1f26a77a25a47f021", "private-round-import", 0),
    ("c325fce1a4a65e4575d943f1b02185d2e5cbf4c4", "tcode_agent/server/chat_socket.py"):
        ("202fbff88aa5d90324fe220f26972e4c45000cae8603d8a876af5f02395975f0", "private-round-import", 0),
    ("db407018f1e0be0d5067ad004f4eeeb3b45d8cee", "tcode_agent/server/chat_socket.py"):
        ("98e833ba39c3edb12f47fa312241b40dc729ef65c2ebfc7e4b32987231d6c119", "private-round-import", 0),
    ("df9d0628f42616c09a86a5d5d352100e6d9505f6", "tcode_agent/server/chat_socket.py"):
        ("a2aba9d8221b757ae5e8c3ff34974cbd009dc9f288d81a1ff88d7163c4fa9ae8", "private-round-import", 0),
    ("ea4edc49c11404e09fa45cedf4754258c930c1f7", "tcode_agent/server/chat_socket.py"):
        ("14eb563a56612d51b358e3a310ecf670a36a01804e8c71a29dd976b6f8fac551", "private-round-import", 0),
    ("f87b645b3d0998f00246336ea55b643ac968acd4", "tcode_agent/server/chat_socket.py"):
        ("1f2f147fcd9f842b257900a3a437a31dfd47e2d5d2201a496450c4755f9b5a23", "private-round-import", 0),
    ("6124a4a44fb5fa26c20f3665eed2f1bcba667c65", "tcode_agent/workspace/async_protein_run.py"):
        ("e6ae1613670dc5d2880626ecf08b819f3047f92b3eb2685b93b7ae026646d06f", "private-round-import", 0),
    ("eccc43b536eb67399a1e05992b5615d6c43f7fe9", "tests/test_gui_dataflow.py"):
        ("b87c6c9e8e638b94e8e28b4b8ec206ef833d6489411e0ee675d4345f8fc6170a", "credential-format", 116),
}

# Local studies and their judge-only tests stay usable on the research checkout.
# No customer data or answer strings belong in this policy.
LOCAL_STUDY_TESTS = frozenset(
    f"tests/test_research_{name}.py"
    for name in ("answer_study", "blind", "check_study", "episodes", "history_eval",
                 "inquiry_study", "prospective", "witness_study")
)
LOCAL_STUDY_FILES = LOCAL_STUDY_TESTS | frozenset("""
evals/research_answer_cases.py evals/research_answer_legacy.py evals/research_answer_study.py
evals/research_audit.py evals/research_blind.html evals/research_blind.py
evals/research_cases.py evals/research_check_cases.py evals/research_check_study.py
evals/research_history.py evals/research_history_cases.py evals/research_inquiry_study.py
evals/research_prospective.py evals/research_witness_cases.py
evals/research_witness_study.py evals/run_research_eval.py
evals/graders/research_answers.py evals/graders/research_checks.py evals/graders/research_witness.py
evals/core/research_answer_episode.py evals/core/research_answer_worker.py
evals/core/research_check_worker.py evals/core/research_episode.py evals/core/research_history_worker.py
evals/core/research_qwen35b.py evals/core/research_witness_worker.py evals/core/research_worker.py
""".split())

# Only reviewed public examples. A different file with the same name needs review,
# including when --force or a hand-built archive bypasses ignore rules.
SAMPLES = {
    "evals/datasets/approval_trace_smoke.jsonl": "311eed3b865c09d39a777f8aadf96644db0a3aef47950b3f419aa12158cd639a",
    "evals/datasets/source_receipts_smoke.jsonl": "b77f7110663485762924f853e06203ccc13ee93e4b3fa7d337af1953d73f65e3",
    ".tcode/skills/csv-data-summarizer/resources/sample.csv": "933c90569ff586255b639b0b1caee9bcbf9ecd7ca088d60a2e6be1383c6b6ab3",
    "examples/plugins/证据核对示例.pdf": "5e00f0b0619052bc837a31eda6ab62840fe1d489b0258ef4ce0c537eefd21788",
    "examples/plugins/文献证据助手.zip": "a38a2c756a0370ac1265946c86dfad837c45c37293c36472e6cd8f8ec80c73a5",
    "exmples/能力测试用例/inputs/T08-plugin-workflow/community-archive-test-plugin-0.1.0.zip":
        "63287c8cdc3091df55a940efdc5ac06f10d8880e55675075cc50d30ef14e6de9",
}
SKILLS = {
    ".tcode": frozenset(("anatomy", "csv-data-summarizer", "docx", "paper-literature-search", "pdf")),
    ".claude": frozenset(("agent-browser", "dogfood", "skill-creator", "test-helper")),
}
# The retired implementation and four instruction files are also blocked if renamed.
# This is release policy only. User-installed tools and historical target IDs remain valid.
RETIRED_ROUND_FILES = frozenset({
    "7b5f211e185a72ee484bc1ff93e2b77a36e0e341ef41466ff8fdea3e5fd7ec54",
    "a59bb149953fa9723f58064aeecf52f290372cfca740fb83f764547da0179ef6",
    "57e6d74e0aa3f37ff99e2271b689fbaf45a125dd92b4505753da318d2d1a363b",
    "0a15e636311eab776d08ce0161637377b05714d9b16721842a5fc6c2c8726df7",
    "fc0775954763cfd3ec83976837c4922b0020e8994fce4e7cd8ff98626acd89f7",
})
# Runner instructions moved with their services. Keep exact copies out
# of distribution even under a different filename or in a nested archive.
PRIVATE_SKILL_MANIFESTS = frozenset({
    "5dd2b45c7087e930071ca8b45dc5d8195d7974c01b4027d4d59d677dcef61f0a",  # evolvepro-runner
    "e1ff2e5e5a25082ab28d1fa4a7a9ad98846a00c678a29e8293eb189b3cc8e444",  # foldx-runner
    "514c6513b0a7bb779826016a3be3f4934f501800a59bb4e21ad6e349a733a759",  # functional-residue-prediction
    "75372fb5164bc94791b4050f299f606cd78cbad6295927c596af6c406b28ac64",  # homology-runner
    "b579b94f4262d89579d1785c5e19c5f2741a8a2fe55572f7c80ba3092bd3417f",  # ligandmpnn-runner
    "350ddfe1085fc64e7ae6d46b0cc604830d28475a26d95b3e32306fd95f49d892",  # multi-model-sequence-mutation-scoring
    "c4102c63c6c99d58179983f926d027dee24a091065faacd48f2e06815f61adac",  # physical-chemical-properties
    "e4f6275e5ad46d6225d831b729298f67f350192d2634208eb11686a2be2225ea",  # placer-runner
    "b04725f51768881ed3826a309992ca1eea773ba5abb8f518c59bf6d38f054737",  # plip-runner
    "5e3222122dde75ed37f10e5b92a15ea27d69d05f7f6ec740167cd881de33f6f5",  # primer-design
    "1183bbdd52cfbab9040b079c8b96f97133ded5bbb28752e972950a07378905d3",  # protein-function-prediction
    "975b7d4b2f575995bf955e29b93fa3f43b33b4391f8fd9def0398ecb075b41a3",  # pythia-runner
    "b16c179686728f410452b5ae112bb099f44d078b6f1303ece3b2d057efd83bc7",  # rfdiffusion-runner
    "85f8a18ccaffe4f0d1d6f844fca0cf8891bae368ea97055cecbc469d31cae9d7",  # simulation-runner
})


def private_copy_rule(digest: str):
    if digest in RETIRED_ROUND_FILES:
        return "private-round-copy"
    if digest in PRIVATE_SKILL_MANIFESTS:
        return "private-skill-copy"
    return None


PRIVATE_DIRS = frozenset("""
    .git .venv .desktop-venv .tcode-asset-history .aws .ssh .gnupg .wrangler .dev.vars
    .pytest_cache __pycache__ node_modules tmcp benchthread-services docs_my workdirs agent_workspace runs upload
    knowledge knowledge-drafts private private-data backups logs secrets .secrets
""".split())
PRIVATE_NAMES = frozenset("""
    credentials.json service-account.json service_account.json token.json secrets.json
    id_ed25519 id_rsa id_ecdsa id_dsa .npmrc .pypirc .netrc .envrc .dev.vars local.properties
    key.properties signing.properties auth.json cookies.txt .ds_store
""".split())
LOCAL_CONFIGS = frozenset("""
    tcode.json mcp.json desktop-mcp.json mcp_agent_config.json mcp_exec_only.json
    mcp_job_protocol_only.json human_review.json plugins.json sandbox_runner_tool_policy.json
    skill_routing.yaml enzyme_ontology.toml
""".split())
PRIVATE_SUFFIX = (
    ".env", ".token", ".key", ".pem", ".p12", ".pfx", ".jks", ".keystore", ".mobileprovision",
    ".log", ".bak", ".bundle", ".sqlite", ".sqlite3", ".db", "-wal", "-shm", "-journal", ".pyc", ".pyo",
)
REVIEW_SUFFIX = (
    ".csv", ".tsv", ".jsonl", ".ndjson", ".parquet", ".xlsx", ".xls", ".docx", ".pptx", ".pdf",
    ".sdf", ".pdb", ".cif", ".fasta", ".fa", ".fastq", ".safetensors", ".ckpt", ".pt", ".pkl",
    ".zip", ".tar", ".tgz", ".tar.gz", ".gz", ".bz2", ".xz", ".7z", ".rar", ".apk", ".aab", ".dmg",
)


PUBLIC_RESEARCH_MODULES = {"evals.research_discovery", "evals.graders.research_decision"}
RESEARCH_IMPORT = re.compile(
    rb"(?m)^[ \t]*(?:from|import)[ \t]+evals(?:\.(core|graders))?"
    rb"(?:\.|[ \t]+import[ \t]+)(research_\w+)\b"
)


def _imports_private_code(data: bytes) -> bool:
    if b"boltz_rounds" not in data and b"tmcp" not in data:
        return False
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError):
        # A malformed candidate with a private module reference needs review.
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            modules = [node.module or "", *(item.name for item in node.names)]
        elif isinstance(node, ast.Import):
            modules = [item.name for item in node.names]
        elif (isinstance(node, ast.Call) and node.args
              and getattr(node.func, "id", getattr(node.func, "attr", "")) in {"__import__", "import_module"}
              and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            modules = [node.args[0].value]
        else:
            continue
        if any(name.split(".")[0] == "tmcp" or "boltz_rounds" in name.split(".") for name in modules):
            return True
    return False


def path_rule(name: str, data: bytes) -> str | None:
    """Only called on canonical, root-relative file names."""
    low = name.casefold()
    parts = low.split("/")
    leaf = parts[-1]
    if "boltz-runner" in parts or "boltz_rounds" in parts or leaf.startswith("boltz_rounds."):
        return "private-round"
    if low.endswith(".py") and _imports_private_code(data):
        return "private-round-import"
    if low in LOCAL_STUDY_FILES or (low.startswith("evals/") and leaf.endswith("_cases.py")):
        return "internal-study"
    if low.startswith(("evals/research_", "evals/core/research_", "evals/graders/research_")):
        if not low.endswith(".py") or low[:-3].replace("/", ".") not in PUBLIC_RESEARCH_MODULES:
            return "unreviewed-study"
    if low.endswith(".py") and b"evals" in data:
        for folder, module in RESEARCH_IMPORT.findall(data):
            target = b".".join(part for part in (b"evals", folder, module) if part)
            if target.decode("ascii") not in PUBLIC_RESEARCH_MODULES:
                return "internal-study-import"
    if any(p in PRIVATE_DIRS or p.startswith((".tcode-local", "tcode-pre-", "private-wfd-"))
           for p in parts):
        return "private-path"
    if (leaf in PRIVATE_NAMES or leaf.endswith(PRIVATE_SUFFIX) or low in LOCAL_CONFIGS
            or leaf.startswith(("config.local.", ".dev.vars.", ".env.")) and leaf != ".env.example"
            or leaf in {".env", "local.env"} or leaf.endswith(".local.json")):
        return "local-config"
    for i, part in enumerate(parts):
        # Wheels and source archives store the same built-ins inside the
        # package. Apply the checkout's review rule there as well.
        if (part == "tcode_agent" and parts[i+1:i+3] == ["skill", "bundled"]
                and (parts[i+3:i+4] != ["skills"] or len(parts) < i+6 or parts[i+4] not in SKILLS[".tcode"])):
            return "unreviewed-skill"
        if part in SKILLS and (parts[i+1:i+2] != ["skills"] or len(parts) < i+4
                               or parts[i+2] not in SKILLS[part]):
            return "unreviewed-skill"
    if low.startswith(("plugins/enzyme_entity_discovery_demo/", "plugins/enzyme_reaction_discovery/")):
        if len(parts) > 2 and parts[2] in {"tests", "docs", "evals"}:
            return "private-plugin-data"
    if (low.startswith(("plugins/protein_research/examples/", "evals/fixtures/", "evals/rsi_"))
            or leaf.startswith("erd-card-")
            or low.startswith(("evals/public_data/", "evals/results/")) and leaf != ".gitkeep"):
        return "private-research-data"
    if name in SAMPLES:
        if hashlib.sha256(data).hexdigest() != SAMPLES[name]:
            return "sample-changed"
    elif low.startswith("evals/datasets/") or leaf.endswith(REVIEW_SUFFIX):
        return "unreviewed-data"
    return None

CANARY = b"BENCHTHREAD_" + b"DO_NOT_DISTRIBUTE_"

# These checks intentionally return only a rule and a line number. Never include
# matched content in an exception, console log, CI summary, or test snapshot.
_TOKEN = re.compile(
    rb"(?:-----BEGIN (?:[A-Z0-9 ]{1,32} )?PRIVATE KEY-----"
    rb"|(?:sk-(?:[A-Za-z0-9_-]{19,})|sb_secret_[A-Za-z0-9_-]{18,}|gh[pousr]_[A-Za-z0-9]{30,}"
    rb"|github_pat_[A-Za-z0-9_]{35,}|glpat-[A-Za-z0-9_-]{15,}|(?:AKIA|ASIA)[0-9A-Z]{16}"
    rb"|AIza[A-Za-z0-9_-]{30,}|xox[baprs]-[A-Za-z0-9-]{16,}|(?:npm|hf)_[A-Za-z0-9]{28,}"
    rb"|pypi-[A-Za-z0-9_-]{50,}|eyJ[A-Za-z0-9_-]{8,}\.[a-zA-Z0-9_-]{8,}\.[a-zA-Z0-9_-]{10,}"
    rb"|hooks\.slack\.com/services/[A-Za-z0-9/]{21,}|(?:open\.feishu\.cn|open\.larksuite\.com)"
    rb"/open-apis/bot/v2/hook/[A-Za-z0-9_-]{22,}))"
)
_INLINE = re.compile(
    rb"(?i)\b(?:https?|ssh|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?|amqps?)://"
    rb"[\w.-]{1,100}:([^/:@\s<>{}\"\x27]{3,128})@[\w.-]{3,}"
    rb"|\b(?:bearer|authorization[\"']?[ \t]*[:=][ \t]*[\"']?(?:site|operator))[ \t]+([a-z0-9+/_.~=-]{15,})"
    rb"|\bbs_sites\b[\"']?[ \t]*[:=][^\r\n]{0,2048}?\bkey[\"']?\s*:\s*[\"']([a-z0-9_.-]{32,256})[\"']"
)
_ASSIGN = re.compile(
    rb"(?i)(?:api[_-]?key|access[_-]?key(?:[_-]?id)?|access[_-]?token|auth[_-]?token|"
    rb"app[_-]?secret|token|password|passwd|secret(?:[_-]?key)?|client[_-]?secret|signing[_-]?key|"
    rb"service[_-]?role[_-]?key|webhook[_-]?secret|supabase[_-]?key|private[_-]?key|"
    rb"bs_admin_key|tcode_site_identity_key)\b"
    rb"""["']?[ \t]{0,12}(?::|=(?!=))[ \t]{0,12}(?:["']([^"'\x00\r\n]{8,320})["']|([a-z0-9_+./~=@%&?#:!-]{12,256}))"""
)
_PLACEHOLDER = re.compile(
    rb"(?i)^(?:\$\{[^}]+}|<[^>]+>|(?:your|replace|change[_-]?me|insert|placeholder)[_-][a-z_-]+|replace-with-[a-z0-9_-]+"
    rb"|[x*]+|[a-z_-]{0,32}(?:example|dummy|fake|mock|sample|fixture|test)[a-z_-]{0,32})$"
)
# These particular lines exercise redaction, rejected login, and proxy examples.
# An edit to the line needs review. No test, directory or secret format is exempt.
TEST_MARKERS = {
    ".claude/skills/agent-browser/references/proxy-support.md": {
        "1cf0d62b8847b81c9d0364a9078ed14a774bde85fd2e6cf0632df23dce686d8c",
        "3b4b23925767cde85a229e4f4b9c0fe89ba7b5a97900700092793cb92494992f",
    },
    "desktop/test/browser.test.cjs": {
        "6637bf17c88a5cdaf98540dd7d10c583efd764e5ccf069f455b502723e247a36",
    },
    "scripts/dshlib/smoke.py": {
        "9043247fbda4689b302c08e869247c9587a1168255d366cf05216364efd2c4b6",
    },
    "tests/p1b/conftest.py": {
        "5beabfda7d542cf9a1732cd13f2a44971f619f3cb2ace14cbd427dbf97b546b5",
    },
    "tests/p1b/test_devices.py": {
        "d91cc5ea2172702d0428d776291ec2e3f6c217c1503183c773a0b58f073c273d",
    },
    "web/src/api/research.delete.test.ts": {
        "fda852df25ffe3b60439eb0321c79df9002ae888df9487dd137b969709de8c87",
    },
}


def _suspicious(value: bytes, quoted: bool) -> bool:
    if _PLACEHOLDER.fullmatch(value):
        return False
    if not quoted and re.fullmatch(rb"(?:self|process|config|settings|os|request|response|args|env)\.[a-zA-Z0-9_.]+", value):
        return False
    # Avoid source identifiers, env variable references and readable examples.
    return (any(48 <= c <= 57 for c in value) and any(65 <= c <= 90 or 97 <= c <= 122 for c in value)
            and len(set(value)) >= 7 or len(value) >= 24 and len(set(value)) >= 15 and value.isalpha())


def markers(data: bytes):
    """Yield (rule, position, bytes for pin comparison) without printing a value."""
    if CANARY in data:
        yield "exclusion-marker", data.index(CANARY), CANARY
    for match in _TOKEN.finditer(data):
        if match.start() and data[match.start()-1:match.start()].isalnum():
            continue
        yield "credential-format", match.start(), match[0]
    if b"\0" in data[:8192]:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            yield from markers(data.decode("utf-16", errors="replace").encode())
        return
    lower = data.lower()
    inline = any(s in lower for s in (b"://", b"bearer", b"authorization", b"bs_sites"))
    for match in _INLINE.finditer(data if inline else b""):
        value = match[1] or match[2] or match[3]
        if not _PLACEHOLDER.fullmatch(value):
            yield "inline-credential", match.start(), value
    if not any(s in lower for s in (b"key", b"token", b"password", b"passwd", b"secret")):
        return
    for match in _ASSIGN.finditer(data):
        if match[2] and (
            data[match.end():match.end()+1] == b"(" and re.fullmatch(rb"[\w.]+", match[2])
            or re.match(rb"(?:\w\.\w+=){3}", match[2])
            or re.fullmatch(rb"\w+\.\w+&\d+\?\w+\.\w+", match[2])
        ):
            continue  # function calls and minified JS assignment chains
        if match[2] and b":" in match[0].split(match[2])[0] and match[2].isalnum():
            # Exclude Python type annotations and unquoted source identifiers.
            if match[2].endswith((b"PrivateKey", b"Token")) or b"_" not in match[2] and match[2].isalpha():
                continue
        value = match[1] or match[2]
        if _suspicious(value, bool(match[1])):
            yield "credential-assignment", match.start(), value


def content_issues(name: str, data: bytes, *, digest=None):
    if issue := private_copy_rule(digest or hashlib.sha256(data).hexdigest()):
        yield issue, 1
    allowed = TEST_MARKERS.get(name, ())
    for rule, pos, _ in markers(data):
        if allowed:
            start = data.rfind(b"\n", 0, pos) + 1
            end = data.find(b"\n", pos)
            line = data[start:end if end != -1 else len(data)].strip()
            if hashlib.sha256(line).hexdigest() in allowed:
                continue
        yield rule, data.count(b"\n", 0, pos) + 1
