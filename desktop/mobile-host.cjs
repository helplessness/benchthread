// Fail closed when the desktop cannot positively identify an unlocked interactive session.
// The foreground terminal has a separate, explicit confirmation flow.
const {execFile} = require('node:child_process');

function localSession(text, uid) {
  const fields = Object.fromEntries(text.trim().split(/\r?\n/).map(s => s.split('=')));
  return fields.User === String(uid) && fields.Active === 'yes' && fields.Remote === 'no' &&
    ['x11','wayland'].includes(fields.Type) && fields.LockedHint === 'no';
}

function mobileHost({platform=process.platform, monitor, screenLocked, env=process.env,
                     uid=process.getuid?.(), execute=execFile}) {
  const isMac = platform === 'darwin';
  let available = isMac ? typeof screenLocked === 'function' : platform === 'win32';
  let safeUntil = 0, inFlight = false, reported = false, timer, stopped = false;
  const unlocked = () => {
    if (!available || stopped) return false;
    try {
      if (isMac) return screenLocked() === false;
      if (platform === 'win32') return ['active','idle'].includes(monitor.getSystemIdleState(60));
      return Date.now() < safeUntil;
    } catch { return false; }
  };
  const observe = notify => {
    if (platform !== 'linux') return;
    function inspect() {
      if (stopped || inFlight) return;
      const sid = /^[a-zA-Z0-9]{1,32}$/.test(env.XDG_SESSION_ID || '') ? env.XDG_SESSION_ID : 'self';
      inFlight = true;
      execute('/usr/bin/loginctl',['show-session',sid,'-p','User','-p','Active','-p','Remote',
        '-p','Type','-p','LockedHint'],{timeout:1200,maxBuffer:1024,env:{LC_ALL:'C'}},(err,text) => {
        inFlight = false;
        if (stopped) return;
        const good = !err && localSession(text,uid);
        available = !err;
        safeUntil = good ? Date.now()+4300 : 0;
        if (reported !== good) { reported = good; notify(good); }
      });
    }
    inspect();
    timer = setInterval(inspect,1800);
    timer.unref();
  };
  return {unlocked, available:()=>available, observe, stop:()=>{ stopped=true; clearInterval(timer); }};
}

module.exports = {mobileHost,localSession};
