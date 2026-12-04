// Authentication for every API call the dashboard and the Ops tab make.
//
// Two ways in, as on the server (api/auth.py):
//   - an OIDC session cookie, for people. fetch sends same-origin cookies
//     by default, so no header is needed.
//   - a bearer token typed into a prompt and kept in localStorage, only
//     when login is not configured.
//
// With a session, a token left in localStorage from before SSO plays no
// part: it is never sent and is removed. Every caller goes through
// authFetch, which waits for sign-in to be settled rather than failing
// for want of a token.

export const TOKEN_LS_KEY = "eo_dashboard_token";

export function createAuth({ fetchImpl, storage, location, prompt }) {
  const state = { session: false, token: null, who: null };
  let ready = null;

  function loginUrl() {
    return "/auth/login?rd=" + encodeURIComponent(location.pathname + location.search);
  }

  async function signIn() {
    try {
      const res = await fetchImpl("/auth/whoami");
      if (res.ok) {
        const who = await res.json();
        if (who.authenticated) {
          state.session = true;
          state.who = who.who || null;
          storage.removeItem(TOKEN_LS_KEY);
          return true;
        }
        // Login is configured but this browser has no session: get one
        // instead of asking for a token.
        location.href = loginUrl();
        return false;
      }
    } catch (e) {
      // No login configured, or the server is unreachable: fall back to
      // the token prompt.
    }
    let t = storage.getItem(TOKEN_LS_KEY);
    if (!t) {
      t = prompt(
        "Enter the API bearer token (matches your config's bearer_token_env).\n" +
          "Stored in localStorage on this device only.",
      );
      if (!t) return false;
      storage.setItem(TOKEN_LS_KEY, t.trim());
    }
    state.token = t.trim();
    return true;
  }

  // One sign-in per page load, however many callers ask.
  function ensureAuth() {
    if (ready === null) ready = signIn();
    return ready;
  }

  function unauthorized(message) {
    const err = new Error(message);
    err.status = 401;
    return err;
  }

  async function authFetch(path, opts = {}) {
    if (!(await ensureAuth())) throw unauthorized("not signed in");
    if (!state.session && !state.token) {
      throw unauthorized("no token — reload to re-enter");
    }
    const headers = Object.assign({}, opts.headers || {});
    if (!state.session) headers.Authorization = `Bearer ${state.token}`;
    const res = await fetchImpl(path, Object.assign({}, opts, { headers }));
    if (res.status === 401) {
      if (state.session) {
        // The session expired underneath us. Send the user back through
        // the identity provider rather than showing an error they cannot
        // act on.
        location.href = loginUrl();
        throw unauthorized("session expired — signing in again");
      }
      storage.removeItem(TOKEN_LS_KEY);
      state.token = null;
      throw unauthorized("unauthorized — token cleared, reload to re-enter");
    }
    return res;
  }

  return { state, ensureAuth, authFetch };
}

// The page's single instance, shared by dashboard.js and ops.js.
export const auth =
  typeof window === "undefined"
    ? null
    : createAuth({
        fetchImpl: (...args) => window.fetch(...args),
        storage: window.localStorage,
        location: window.location,
        prompt: (msg) => window.prompt(msg),
      });
