import { describe, it, expect } from "vitest";
import { createAuth, TOKEN_LS_KEY } from "../src/optimiser/api/static/auth.js";

// Every authenticated call in the dashboard and the Ops tab goes through
// one auth object. With an SSO session the cookie authenticates and a
// token left in localStorage from before SSO must play no part.

function fakeStorage(initial = {}) {
  const m = new Map(Object.entries(initial));
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

function setup({ whoami, stored = {}, status = 200, prompt = () => null } = {}) {
  const calls = [];
  const fetchImpl = async (path, opts = {}) => {
    calls.push({ path, opts });
    if (path === "/auth/whoami") {
      if (whoami === undefined) throw new Error("no login configured");
      return { ok: true, status: 200, json: async () => whoami };
    }
    return { ok: status < 400, status, json: async () => ({}) };
  };
  const storage = fakeStorage(stored);
  const location = { href: "/dashboard", pathname: "/dashboard", search: "?tab=ops" };
  const auth = createAuth({ fetchImpl, storage, location, prompt });
  return { auth, calls, storage, location };
}

const sentAuthHeader = (calls, path) =>
  (calls.find((c) => c.path === path).opts.headers || {}).Authorization;

describe("with an SSO session", () => {
  it("sends no bearer even when an old token is stored", async () => {
    const { auth, calls } = setup({
      whoami: { authenticated: true, who: "sam" },
      stored: { [TOKEN_LS_KEY]: "old-token" },
    });
    await auth.ensureAuth();

    await auth.authFetch("/ops/solve");

    expect(sentAuthHeader(calls, "/ops/solve")).toBeUndefined();
  });

  it("drops the stored token so nothing can fall back to it", async () => {
    const { auth, storage } = setup({
      whoami: { authenticated: true, who: "sam" },
      stored: { [TOKEN_LS_KEY]: "old-token" },
    });

    await auth.ensureAuth();

    expect(storage.getItem(TOKEN_LS_KEY)).toBeNull();
  });

  it("sends the user back through login on a 401", async () => {
    const { auth, location } = setup({ whoami: { authenticated: true }, status: 401 });
    await auth.ensureAuth();

    await expect(auth.authFetch("/dashboard/stream")).rejects.toThrow();

    expect(location.href).toBe("/auth/login?rd=" + encodeURIComponent("/dashboard?tab=ops"));
  });
});

describe("with a bearer token and no login configured", () => {
  it("sends the stored token", async () => {
    const { auth, calls } = setup({ stored: { [TOKEN_LS_KEY]: "tok" } });
    await auth.ensureAuth();

    await auth.authFetch("/modes/conserve", { method: "DELETE" });

    expect(sentAuthHeader(calls, "/modes/conserve")).toBe("Bearer tok");
  });

  it("clears a rejected token", async () => {
    const { auth, storage } = setup({ stored: { [TOKEN_LS_KEY]: "bad" }, status: 401 });
    await auth.ensureAuth();

    await expect(auth.authFetch("/ops/solve")).rejects.toThrow();

    expect(storage.getItem(TOKEN_LS_KEY)).toBeNull();
  });

  it("marks a 401 so callers can stop retrying", async () => {
    const { auth } = setup({ stored: { [TOKEN_LS_KEY]: "bad" }, status: 401 });

    await expect(auth.authFetch("/dashboard/stream")).rejects.toMatchObject({ status: 401 });
  });

  it("refuses to send a cleared token", async () => {
    const { auth, calls } = setup({ stored: { [TOKEN_LS_KEY]: "bad" }, status: 401 });
    await expect(auth.authFetch("/ops/solve")).rejects.toThrow();

    await expect(auth.authFetch("/ops/modbus")).rejects.toMatchObject({ status: 401 });

    expect(calls.some((c) => c.path === "/ops/modbus")).toBe(false);
  });
});

describe("before sign-in", () => {
  it("waits for ensureAuth instead of failing for want of a token", async () => {
    const { auth, calls } = setup({ whoami: { authenticated: true } });

    const pending = auth.authFetch("/ops/state");
    await auth.ensureAuth();
    await pending;

    expect(sentAuthHeader(calls, "/ops/state")).toBeUndefined();
  });

  it("asks the server only once however many callers wait", async () => {
    const { auth, calls } = setup({ whoami: { authenticated: true } });

    await Promise.all([auth.ensureAuth(), auth.ensureAuth(), auth.authFetch("/ops/state")]);

    expect(calls.filter((c) => c.path === "/auth/whoami")).toHaveLength(1);
  });
});
