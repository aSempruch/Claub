// The ports the browser tests' fake and app server listen on. CLAUB_E2E_PORTS="<fake>,<app>" moves
// them, so two checkouts can run their browser tests at once.
const [fake, app] = (process.env.CLAUB_E2E_PORTS ?? "9431,5188").split(",").map(Number);
export const FAKE_PORT = fake;
export const APP_PORT = app;
export const FAKE_URL = `http://127.0.0.1:${FAKE_PORT}`;
export const APP_URL = `http://127.0.0.1:${APP_PORT}`;
