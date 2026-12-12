/* global React */
/* The clinician's Reva runtime token — the pieces both pages need.

   Loaded by the sign-in page (step 1, before choosing a clinician: hs-signin.jsx)
   and by the workspace (replace / reconnect: hs-app.jsx), each as its own
   text/babel script BEFORE the page's own. Classic scripts share one global
   scope, so everything here is visible there — which is also why this file
   uses React.useState and friends rather than destructuring them: hs-app.jsx
   already declares those names at the top level. */

// The SERVER uses it: step 1 of sign-in hands it over once, the BFF keeps it in
// this browser's session and sends it with every supervisor invocation
// (src/healthsphere/reva-token.js). This browser copy exists only so that
// signing in again — a server restart, a persona switch, an expired session —
// does not ask for it again.
//
//   "Remember on this browser" on   localStorage, expires after 12 hours
//   "Remember on this browser" off  sessionStorage: this tab, until it closes
//
// Never put it in a URL, a log line or an error message. Every storage access
// is guarded: private windows and blocked site data throw.
const HS_REVA_KEY = "healthsphere.reva.runtime-token.v1";
const HS_REVA_REMEMBER_HOURS = 12;
// The store's display name in the Reva console, so the person signing in can
// find it. It is also where the Run Time Attribute prefix comes from
// (HITL_ATTR_PREFIX=HealthsphereClinicalAssistantApp_), so the two change together.
const HS_REVA_POLICY_STORE_NAME = "Healthsphere Clinical Assistant App";
const HS_REVA_SHAPE = /^[A-Za-z0-9_\-+/=]+(\.[A-Za-z0-9_\-+/=]*){2,4}$/;
const HS_REVA_EVENT = "hs:reva-reconnect";

const hsReva = {
  norm(raw) { return String(raw || "").trim().replace(/^bearer\s+/i, "").trim(); },
  looksLike(raw) { const t = this.norm(raw); return t.length > 20 && t.length <= 8192 && HS_REVA_SHAPE.test(t); },
  _store(kind) { try { return kind === "local" ? window.localStorage : window.sessionStorage; } catch (_) { return null; } },
  _read(kind) {
    try {
      const st = this._store(kind); const raw = st && st.getItem(HS_REVA_KEY);
      if (!raw) return null;
      const v = JSON.parse(raw);
      if (!v || typeof v.token !== "string" || !v.token) return null;
      if (v.expiresAt !== null && !(Number(v.expiresAt) > Date.now())) { st.removeItem(HS_REVA_KEY); return null; }
      return v;
    } catch (_) { return null; }
  },
  load() {
    const tab = this._read("session"); if (tab) return { token: tab.token, remembered: false };
    const kept = this._read("local"); return kept ? { token: kept.token, remembered: true } : null;
  },
  save(token, remember) {
    try {
      const l = this._store("local"), t = this._store("session");
      if (remember) {
        t && t.removeItem(HS_REVA_KEY);
        l && l.setItem(HS_REVA_KEY, JSON.stringify({ token, expiresAt: Date.now() + HS_REVA_REMEMBER_HOURS * 3600e3 }));
      } else {
        l && l.removeItem(HS_REVA_KEY);
        t && t.setItem(HS_REVA_KEY, JSON.stringify({ token, expiresAt: null }));
      }
    } catch (_) { /* storage unavailable: the server session still has it */ }
  },
  forget() { for (const k of ["local", "session"]) { try { const st = this._store(k); st && st.removeItem(HS_REVA_KEY); } catch (_) {} } },
  forgetTab() { try { const st = this._store("session"); st && st.removeItem(HS_REVA_KEY); } catch (_) {} },
  async _call(method, body) {
    const r = await fetch("/healthsphere/api/reva/token", {
      method, credentials: "include", cache: "no-store",
      headers: body ? { "content-type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    if (r.status === 401) { window.location.href = "/healthsphere/auth/login"; throw new Error("401"); }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(data.error || ("Could not reach HealthSphere (HTTP " + r.status + ").")); e.status = r.status; throw e; }
    return data;
  },
  connect(token) { return this._call("PUT", { token: this.norm(token) }); },
  disconnect() { return this._call("DELETE"); },
  request(reason) { window.dispatchEvent(new CustomEvent(HS_REVA_EVENT, { detail: { reason } })); },
};

async function hsCopy(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (_) {
    // No async clipboard outside a secure context (plain-HTTP VM): a transient
    // selection instead, removed straight away.
    try {
      const ta = document.createElement("textarea");
      ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      const ok = document.execCommand("copy"); document.body.removeChild(ta); return ok;
    } catch (_) { return false; }
  }
}

// A secret field: masked by default, with Show/Hide and Copy. A shown value
// re-masks itself after 30 s and whenever the tab is hidden. Password managers
// are told to keep out — this is not the clinician's password.
function MaskedTokenField({ id, value, onChange, readOnly, invalid, describedBy, autoFocus, onEnter }) {
  const [shown, setShown] = React.useState(false);
  const [copied, setCopied] = React.useState("");
  React.useEffect(() => { if (!shown) return; const t = setTimeout(() => setShown(false), 30000); return () => clearTimeout(t); }, [shown]);
  React.useEffect(() => {
    const hide = () => { if (document.visibilityState === "hidden") setShown(false); };
    document.addEventListener("visibilitychange", hide);
    return () => document.removeEventListener("visibilitychange", hide);
  }, []);
  const copy = async () => { const ok = await hsCopy(value); setCopied(ok ? "ok" : "fail"); setTimeout(() => setCopied(""), 2000); };
  return (
    <div>
      <div className={"rv-field" + (invalid ? " invalid" : "") + (readOnly ? " ro" : "")}>
        <input id={id} type={shown ? "text" : "password"} value={value} readOnly={readOnly}
          onChange={(e) => onChange && onChange(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && onEnter) onEnter(); }}
          placeholder={readOnly ? "" : "Paste the policy store's OAuth Token"}
          autoFocus={autoFocus} aria-invalid={invalid || undefined} aria-describedby={describedBy}
          autoComplete="off" autoCorrect="off" autoCapitalize="off" spellCheck={false}
          data-1p-ignore="" data-lpignore="true" data-bwignore="" data-form-type="other" />
        <button type="button" className="rv-icon" onClick={() => setShown((v) => !v)} disabled={!value}
          aria-pressed={shown} aria-controls={id} aria-label={shown ? "Hide token" : "Show token"} title={shown ? "Hide" : "Show"}>
          {shown ? "Hide" : "Show"}
        </button>
        <button type="button" className="rv-icon" onClick={copy} disabled={!value} aria-label="Copy token" title="Copy">
          {copied === "ok" ? "Copied" : "Copy"}
        </button>
      </div>
      <span className="rv-sr" aria-live="polite">{copied === "ok" ? "Token copied" : copied === "fail" ? "Could not copy" : ""}</span>
      {copied === "fail" && <p className="rv-err">Couldn't copy here. Show the token, then select it and copy.</p>}
    </div>
  );
}

const HS_REVA_REASON = {
  required: "This session has no OAuth Token for your Reva policy store. Connect the policy store to keep using the Care Assistant.",
  rejected: "Reva Trust Guardian could not verify the OAuth Token on the last request. If this keeps happening, the token may have expired or belong to a different environment. Paste a current one below.",
};

// The token form — the Connect step and the Replace dialog both use it.
function RevaTokenForm({ reason, onConnected, onCancel, cancelLabel, initialError }) {
  const saved = hsReva.load();
  const [token, setToken] = React.useState("");
  const [remember, setRemember] = React.useState(saved ? saved.remembered : true);
  const [error, setError] = React.useState(initialError || "");
  const [busy, setBusy] = React.useState(false);
  const valid = hsReva.looksLike(token);
  const hint = token.length > 0 && !valid;
  const submit = async () => {
    if (!valid || busy) return;
    setBusy(true); setError("");
    try {
      const next = await hsReva.connect(token);
      hsReva.save(hsReva.norm(token), remember);
      setToken("");
      onConnected(next);
    } catch (e) { setError(e.message || "Could not connect."); }
    finally { setBusy(false); }
  };
  return (
    <form className="rv-form" autoComplete="off" noValidate onSubmit={(e) => { e.preventDefault(); submit(); }}>
      {reason && HS_REVA_REASON[reason] && <div className="rv-warn" role="status">{HS_REVA_REASON[reason]}</div>}
      <label htmlFor="rv-token" className="rv-label">OAuth Token</label>
      <MaskedTokenField id="rv-token" value={token} autoFocus onEnter={submit}
        onChange={(v) => { setToken(v); if (error) setError(""); }}
        invalid={!!error || hint} describedBy="rv-help rv-error" />
      <p id="rv-help" className="rv-help">In the Reva console, open the policy store <b>{HS_REVA_POLICY_STORE_NAME}</b>, go to <b>Settings &rarr; Connect to Reva Trust Guardian</b> and copy the <b>OAuth Token</b>.</p>
      <p id="rv-error" role="alert" className="rv-err">{error || (hint ? "That doesn't look like an OAuth Token yet." : "")}</p>
      <label className="rv-check">
        <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
        <span>
          Remember on this browser for {HS_REVA_REMEMBER_HOURS} hours
          <small>Off: forgotten when this tab closes. Don't use on a shared workstation.</small>
        </span>
      </label>
      <div className="rv-actions">
        {onCancel && <button type="button" className="rv-btn ghost" onClick={onCancel} disabled={busy}>{cancelLabel || "Cancel"}</button>}
        <button type="submit" className="rv-btn primary" disabled={!valid || busy}>{busy ? "Connecting…" : "Connect"}</button>
      </div>
    </form>
  );
}

// The Connect card: step 1 on the sign-in page, and the way back in the
// workspace for a session that has lost its token.
function RevaConnectCard({ stepLabel, lede, reason, initialError, onConnected, onBack, footer }) {
  return (
    <div className="rv-card">
      <div className="rv-top">
        <div className="brand"><span className="mark" />HealthSphere</div>
        {stepLabel && <span className="rv-step">{stepLabel}</span>}
      </div>
      <h1>Connect your Reva policy store</h1>
      <p className="rv-lede">{lede}</p>
      <RevaTokenForm reason={reason} initialError={initialError} onConnected={onConnected}
                     onCancel={onBack} cancelLabel="Back" />
      <p className="rv-note">Sent only to this app's server for your session, and from there to Reva with each request. It is never shown in full unless you choose Show.</p>
      {footer}
    </div>
  );
}
