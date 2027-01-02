const { spawn } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');

// A source checkout can be rebuilt or fast-forwarded while a window is open.
// Pin the same public build for the local shell and all its station frames.
function desktopAssets(projectRoot, temporary, packaged) {
  if (packaged) return { directory: path.join(projectRoot, 'backend', '_internal', 'tcode_agent', 'server', 'static') };
  const built = path.join(projectRoot, 'web', 'dist');
  const source = fs.existsSync(path.join(built, 'index.html')) ? built : path.join(projectRoot, 'tcode_agent', 'server', 'static');
  const directory = fs.mkdtempSync(path.join(temporary, 'bt-desktop-ui-'));
  const clean = () => fs.rmSync(directory, {recursive: true, force: true});
  try {
    const files = ['desktop.html', 'index.html', 'molstar.html'];
    if (fs.existsSync(path.join(source, 'phone.html'))) files.push('phone.html');
    const entries = files.map(file => fs.readFileSync(path.join(source, file)));
    for (const file of [...files, 'assets', 'vendor']) {
      fs.cpSync(path.join(source, file), path.join(directory, file), {
        recursive: true, mode: fs.constants.COPYFILE_FICLONE,
        filter: location => {
          const info = fs.lstatSync(location);
          if (!info.isDirectory() && !info.isFile()) throw Error('桌面资源中存在异常文件');
          return true;
        },
      });
    }
    for (const [i, file] of files.entries()) {
      const initial = entries[i];
      if (!initial.equals(fs.readFileSync(path.join(directory, file))) ||
          !initial.equals(fs.readFileSync(path.join(source, file)))) throw Error('桌面资源正在更新，请稍后重试');
    }
    return {directory, clean};
  } catch (error) {
    clean();
    throw error;
  }
}

function validateReady(message) {
  if (message.type !== 'ready' || message.protocol !== 1 ||
      !Number.isInteger(message.port) || message.port < 1 || message.port > 65535) {
    throw new Error('本地后端返回了不兼容的启动协议');
  }
  return `http://127.0.0.1:${message.port}`;
}

function isLocalNavigation(url, origin) {
  try { return new URL(url).origin === origin; } catch { return false; }
}

function isExternalLink(url) {
  try { return ['https:', 'http:', 'mailto:'].includes(new URL(url).protocol); }
  catch { return false; }
}

function backendEnvironment(source) {
  const keys = [
    'PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'USER', 'LOGNAME', 'SystemRoot', 'WINDIR',
    ...(process.platform === 'win32' ? ['USERPROFILE','LOCALAPPDATA','APPDATA','TEMP','TMP'] : []),
    'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE',
    'TCODE_DESKTOP_TEST_INSTANCE', 'TCODE_DESKTOP_ENV_FILE', 'TCODE_ENV_FILE', 'TCODE_MOBILE_DIAGNOSTICS',
    'TCODE_CONTEXT_COMPACTION_ENABLED', 'TCODE_LEGACY_SESSION_COMPACTION', 'TCODE_COMPACTION_AUTO',
    'TCODE_COMPACTION_MODEL_CONTEXT_LIMIT', 'TCODE_OPENAI_MAX_INPUT_CHARS',
    'TCODE_COMPACTION_RESERVED_TOKENS', 'TCODE_COMPACTION_BUFFER_TOKENS',
    'TCODE_COMPACTION_PRUNE', 'TCODE_COMPACTION_PRUNE_MINIMUM_TOKENS', 'TCODE_COMPACTION_PRUNE_PROTECT_TOKENS',
    'TCODE_COMPACTION_PROTECTED_TOOLS', 'TCODE_COMPACTION_SUMMARY_CONTEXT_TOKENS',
    'TCODE_COMPACTION_SUMMARY_PER_MESSAGE_TOKENS', 'TCODE_COMPACTION_RECENT_KEEP_MESSAGES',
    'TCODE_COMPACTION_RECENT_MESSAGE_TOKENS',
    'TCODE_OUTCOME_GUARD', 'TCODE_OUTCOME_INTENT_PLANNER_ENABLED', 'TCODE_OUTCOME_PLANNER_TIMEOUT_SECONDS',
    'TCODE_OUTCOME_VALIDATOR_TIMEOUT_SECONDS', 'TCODE_DETERMINISTIC_VERIFIER_ENABLED', 'TCODE_EXPOSE_OUTCOME_VALIDATION',
    'TCODE_MODEL_CONTEXT_ASSEMBLY', 'TCODE_MODEL_CONTEXT_ACTIVATION_TOKENS', 'TCODE_MODEL_CONTEXT_TARGET_TOKENS',
    'TCODE_MODEL_CONTEXT_RECENT_TURNS', 'TCODE_MODEL_CONTEXT_USER_CHARS', 'TCODE_MODEL_CONTEXT_ASSISTANT_CHARS',
    'TCODE_MODEL_CONTEXT_TOOL_CHARS', 'TCODE_MODEL_CONTEXT_CHECKPOINT_CHARS', 'TCODE_MODEL_CONTEXT_MAX_PREDICTED_LATENCY_MS',
    'TCODE_MODEL_CONTEXT_INPUT_TOKENS_PER_SECOND', 'TCODE_MODEL_CONTEXT_REPETITION_RATIO', 'TCODE_MODEL_CONTEXT_REPETITION_MIN_TOKENS',
    'TCODE_CONFIG_ROOT', 'TCODE_WORKSPACE_STATE_DB', 'TCODE_AGENT_GATEWAY_DB',
    'TCODE_GO_CLI_DB', 'TCODE_OPENCODE_BIN', 'TCODE_CODEX_BIN', 'CODEX_HOME', 'TCODE_CLIENT_BIN_DIR', 'TCODE_CLIENT_LOGIN_HOME',
    'TCODE_HOST_REGISTRY', 'TCODE_SITE_PROFILE', 'TCODE_DESKTOP_MCP_CONFIG',
    'TCODE_DESKTOP_MANAGED_JOB_PROTOCOL', 'TCODE_DESKTOP_PAUSE_REMOTE_SERVICES',
    'TCODE_AGENT_REACH_PYTHON', 'TCODE_AGENT_REACH_CHANNELS',
    'TCODE_ARTIFACT_IMPORT_ACCESS', 'TCODE_ARTIFACT_UPLOAD_ACCESS',
    'TCODE_MANAGED_JOB_PROTOCOL', 'no_proxy', 'NO_PROXY',
    'TCODE_DESKTOP_ALLOW_HOST_TMP', 'TCODE_DESKTOP_CONTAINER_IMAGE',
    'TCODE_DESKTOP_CONTAINER_PROFILES', 'TCODE_DESKTOP_DEV_LOCAL_SERVICES',
    'TCODE_DESKTOP_ARTIFACT_SERVICE_URL',
    'TCODE_RESEARCH_ENABLED', 'TCODE_RESEARCH_PACK_IMPORT_RECOVERY_ENABLED',
    'TCODE_RESEARCH_PACK_ENABLED', 'TCODE_RESEARCH_PACK_IMPORT_ENABLED',
    'TCODE_RESEARCH_ATTRIBUTION_ENABLED', 'TCODE_RESEARCH_TOPICS_ENABLED',
    'TCODE_RESEARCH_EPISODES_ENABLED', 'TCODE_RESEARCH_KNOWLEDGE_LINKS_ENABLED',
    'TCODE_EVIDENCE_BACKGROUND_INDEX', 'TCODE_EVIDENCE_SEMANTIC_SEARCH',
    'TCODE_ONTOLOGY_DISABLE_DOMAIN_PLUGINS',
    'TCODE_RESEARCH_CONTINUATION_ENABLED', 'TCODE_RESEARCH_STORE_ROOT',
    'TCODE_RESEARCH_DECISION_MODE', 'TCODE_RESEARCH_MODEL_RATES',
    'TCODE_RESEARCH_PACK_EXPORT_ROOT', 'TCODE_RESEARCH_PACK_IMPORT_ROOT',
  ];
  if (/^(0|off|no|false)$/i.test(source.TCODE_MCP_APPS_ENABLED)) keys.push('TCODE_MCP_APPS_ENABLED');
  if (source.TCODE_DESKTOP_TEST_INSTANCE === '1') {
    // The isolated fixture explicitly selects the engine and its discovery
    // stub. createTestInstance never inherits these switches from the shell.
    keys.push('TCODE_DESKTOP_FIXTURE_DIR', 'TCODE_USE_SWARMS', 'TCODE_HARNESS_ALLOWED_RUNTIME_IDS', 'TCODE_EXTERNAL_HARNESSES_ENABLED',
      'TCODE_AUTO_MEMORY_ENABLED');
    // The populated workbench serves its disposable, read-only job registry on loopback.
    if (/^http:\/\/127\.0\.0\.1:\d{1,5}$/.test(source.TMCP_JOB_PROTOCOL_API_BASE || '')) {
      keys.push('TMCP_JOB_PROTOCOL_API_BASE', 'TMCP_JOB_PROTOCOL_API_TOKEN');
    }
  }
  return Object.fromEntries(keys.filter(key => Object.hasOwn(source, key)).map(key => [key, source[key]]));
}

function privateLog(logPath) {
  const parent = path.dirname(logPath);
  fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
  const dir = fs.lstatSync(parent);
  if (!dir.isDirectory() || dir.uid !== process.getuid() || (dir.mode & 0o022)) {
    throw new Error('不可信的后端日志目录');
  }
  const fd = fs.openSync(logPath, fs.constants.O_WRONLY | fs.constants.O_APPEND |
    fs.constants.O_CREAT | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK, 0o600);
  try {
    const info = fs.fstatSync(fd);
    if (!info.isFile() || info.uid !== process.getuid() || info.nlink !== 1) {
      throw new Error('不可信的后端日志文件');
    }
    fs.fchmodSync(fd, 0o600);
    return fs.createWriteStream(logPath, { fd, autoClose: true });
  } catch (error) {
    fs.closeSync(fd);
    throw error;
  }
}

function startBackend({ projectRoot, runtimeRoot, logPath, python, backendExecutable, uiRoot, environment = process.env, onReserved, onExit, modelSecret, inference }) {
  const token = randomBytes(32).toString('hex');
  const windows = process.platform === 'win32';
  const executable = backendExecutable || (windows ? python : '/bin/bash');
  const args = backendExecutable ? [] : windows ? ['-B', '-m', 'tcode_agent.server.desktop_launcher'] :
    [path.join(projectRoot, 'desktop/backend.sh')];
  const child = spawn(executable, args, {
    cwd: backendExecutable ? path.dirname(backendExecutable) : projectRoot,
    env: {
      ...backendEnvironment(environment),
      ...(uiRoot && !backendExecutable ? { TCODE_DESKTOP_UI_ROOT: uiRoot } : {}),
      TCODE_DESKTOP_NEGOTIATE: '1',
      PYTHONDONTWRITEBYTECODE: '1',
      TCODE_DESKTOP_PYTHON: python,
      // Reuse the shipped Node runtime; never expose the host PATH to jobs.
      TCODE_DESKTOP_NODE: process.versions.electron ? process.execPath : '',
      TCODE_DESKTOP_RUNTIME: runtimeRoot,
      PYTHONUNBUFFERED: '1',
    },
    detached: !windows, windowsHide: true,
    // fd 3 is a private startup channel, never parsed from application logs.
    stdio: ['pipe', 'pipe', 'pipe', 'pipe', modelSecret ? 'pipe' : 'ignore', inference ? 'pipe' : 'ignore'],
  });
  // Drain startup errors without touching another owner's log file.
  let log;
  child.stdout.on('data', data => log?.write(data));
  child.stderr.on('data', data => log?.write(data));
  child.once('close', () => log?.end());
  let stopped = false;
  let stopPromise;
  child.stdin.on('error', () => {}); // A startup failure can close stdin first.
  // Leave stdin open: EOF also lets the backend detect a crashed desktop parent.
  const ready = new Promise((resolve, reject) => {
    // The authoritative session projection alone can take ~58s on a cold
    // 2.7GB runtime. Keep the host alive long enough for the subsequent
    // bounded startup hooks instead of killing a healthy backend at 60s.
    const timer = setTimeout(() => finish(new Error('本地后端在 120 秒内未就绪')), 120000);
    const lines = readline.createInterface({ input: child.stdio[3] });
    let finished = false;
    const finish = (error, value) => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      lines.close();
      if (error) {
        child.stdin.destroy();
        reject(error);
      } else resolve(value);
    };
    let identified = false;
    let acknowledged = false;
    lines.on('line', async line => {
      if (finished || stopped) return;
      try {
        const message = JSON.parse(line);
        if (message.type === 'blocked') {
          const reason = /^[a-z_]{2,80}$/.test(message.reason) ? message.reason : 'unavailable';
          if (reason === 'desktop_empty_root_required') {
            throw new Error(`本机目录已有数据，暂时无法确认归属。请保留原目录，首次启动请使用空目录。\n${runtimeRoot}`);
          }
          throw new Error(`无法安全打开本机目录 ${runtimeRoot}（${reason}）。请检查目录占用、归属和恢复状态。旧目录请保留原件，首次启动请选择新空目录。`);
        }
        if (message.type === 'identity' && message.protocol === 2 && !identified &&
            /^[0-9a-f]{32}$/.test(message.instance) && message.root === fs.realpathSync(runtimeRoot) &&
            typeof message.background === 'boolean') {
          identified = true;
          // POSIX mode bits are not a Windows ACL. Never write plaintext
          // diagnostics into an unverified user directory.
          if (!windows) {
            log = privateLog(logPath);
            log.on('error', error => { console.error(error.message); });
          }
          const payload = await onReserved?.(message);
          if (!stopped && !finished) {
            if (payload?.models || payload?.bootstrap) throw new Error('禁止传递整批凭据');
            if (modelSecret) {
              const channel = child.stdio[4];
              let frame = '';
              channel.on('error', () => channel.destroy());
              channel.setEncoding('utf8');
              channel.on('data', data => {
                frame += data;
                if (stopped || frame.length > 256) return channel.destroy();
                if (!frame.endsWith('\n')) return;
                const match = /^(read|has) (TCODE_DESKTOP_MODEL_[A-Z0-9_]{1,64}_KEY) ([a-f0-9]{64})\n$/.exec(frame);
                const auxiliary = /^service (TMCP_SERVICE_API_TOKEN|(?:[A-Z][A-Z0-9_]{0,48}_)?ARTIFACT(?:_[A-Z0-9_]{1,64})?_TOKEN|TCODE_GROQ_API_KEY|TCODE_PLUGIN_TOKEN_[A-Z0-9_]{1,64})\n$/.exec(frame);
                frame = '';
                if (!match && !auxiliary) return channel.destroy();
                try {
                  const name = auxiliary?.[1];
                  const value = name ? (Object.hasOwn(environment, name) ? environment[name] : '')
                    : modelSecret(match[2], match[3], match[1]);
                  if (typeof value !== 'string' || value.length > 8192) return channel.destroy();
                  channel.write(JSON.stringify(match?.[1] === 'has' ? Boolean(value) : value) + '\n');
                } catch { channel.write('null\n'); }
              });
            }
            acknowledged = true;
            if (inference) require('./inference-channel.cjs').connect(child.stdio[5], inference);
            child.stdin.write(JSON.stringify({ ...payload, token, model_channel: Boolean(modelSecret), inference_channel: Boolean(inference) }) + '\n');
          }
          return;
        }
        if (!acknowledged) throw new Error('未收到已提交的本机身份确认');
        finish(null, validateReady(message));
      } catch (error) {
        finish(error);
      }
    });
    child.once('error', error => finish(error));
    child.once('exit', (code, signal) => {
      finish(new Error(`本地后端已退出（${signal || code}）`));
      if (!stopped) {
        void stop();
        onExit?.(code, signal);
      }
    });
  });

  function stop() {
    if (stopPromise) return stopPromise;
    stopped = true;
    stopPromise = new Promise(resolve => {
      const signalGroup = signal => {
        if (!child.pid) return;
        if (windows) {
          // EOF allows orderly shutdown, including withdrawal of the phone
          // route. A live, owned child handle is the only kill target.
          if (signal === 'SIGTERM') child.stdin.end();
          else if (child.exitCode === null && child.signalCode === null) child.kill();
          return;
        }
        try { process.kill(-child.pid, signal); }
        catch (error) {
          // The process may already be reaped, or macOS may reject signalling
          // its former process group during teardown. Either means there is
          // nothing left for this owned launcher to wait on.
          if (!['ESRCH', 'EPERM'].includes(error.code)) throw error;
        }
      };
      const finish = () => {
        clearTimeout(timer);
        // A parent can exit before a stubborn child. Reap its remaining group.
        signalGroup('SIGKILL');
        child.stdin.destroy();
        resolve();
      };
      // Kill only this launch's process group, never processes selected by name.
      // Sending SIGKILL is not an exit acknowledgement. A restart must wait
      // for the owned launcher to release its runtime and be reaped.
      const timer = setTimeout(() => signalGroup('SIGKILL'), 10000);
      child.once('exit', finish);
      signalGroup('SIGTERM');
      if (child.exitCode !== null || child.signalCode !== null || !child.pid) finish();
    });
    return stopPromise;
  }
  // A previous launch's log may exist even if this instance never acquired
  // the directory. Only offer a log after this launch actually opened it.
  // Truncate only this launch's verified append descriptor. Never reopen a renderer-supplied path.
  function diagnostics(clear = false) {
    if (!log || log.destroyed || log.closed || !Number.isInteger(log.fd)) return null;
    const info = fs.fstatSync(log.fd);
    if (!info.isFile() || info.nlink !== 1 || info.uid !== process.getuid()) return null;
    if (clear) fs.ftruncateSync(log.fd, 0);
    return fs.fstatSync(log.fd).size;
  }
  return { ready, stop, token, child, diagnostics, get logOpened() { return Boolean(log); } };
}

module.exports = { desktopAssets, backendEnvironment, startBackend, validateReady, isLocalNavigation, isExternalLink };
