/* global React, ReactDOM, hsReva, RevaConnectCard */
/* Step 1 of sign-in: the Reva policy store's runtime token, before choosing a
   clinician. Mounted on /healthsphere/signin (routes.js), which renders step 2 —
   the clinician picker — server-side and keeps it hidden until a token is in.

   The status comes embedded in the page (window.__HS_REVA__). A token this
   browser remembered is re-submitted without asking, so after a sign-out the
   next clinician lands straight on step 2. "Change" on step 2 comes back here. */

function SigninStep1() {
  const [status, setStatus] = React.useState(window.__HS_REVA__ || {});
  const [changing, setChanging] = React.useState(false);
  const [tried, setTried] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");

  React.useEffect(() => {
    if (!status.required || status.connected || tried) return;
    setTried(true);
    const saved = hsReva.load();
    if (!saved) return;
    setBusy(true);
    hsReva.connect(saved.token)
      .then(setStatus)
      .catch((e) => {
        if (e.status === 400) hsReva.forget();   // not worth keeping if the server will not hold it
        setError("Your saved token wasn't accepted: " + (e.message || "unknown error"));
      })
      .finally(() => setBusy(false));
  }, [status, tried]);

  const ask = !!status.required && (!status.connected || changing);

  // Step 2 is server-rendered: show or hide it, and keep its fingerprint current.
  React.useEffect(() => {
    const step2 = document.getElementById("rv-step2");
    if (step2) step2.hidden = ask || busy;
    const fp = document.getElementById("rv-fp");
    if (fp) fp.textContent = "••••" + (status.fingerprint || "");
  }, [ask, busy, status]);

  React.useEffect(() => {
    const change = document.getElementById("rv-change");
    if (!change) return;
    const on = () => setChanging(true);
    change.addEventListener("click", on);
    return () => change.removeEventListener("click", on);
  }, []);

  if (busy) return <div className="rv-wait">Connecting to your Reva policy store…</div>;
  if (!ask) return null;
  return (
    <RevaConnectCard stepLabel="Step 1 of 2" initialError={error}
      lede="Every step the Care Assistant takes is authorized by Reva Trust Guardian against your policy store. Paste the policy store's OAuth Token, then choose who to sign in as."
      onBack={changing && status.connected ? () => setChanging(false) : null}
      onConnected={(s) => { setError(""); setChanging(false); setStatus(s); }} />
  );
}

ReactDOM.createRoot(document.getElementById("rv-step1")).render(<SigninStep1 />);
