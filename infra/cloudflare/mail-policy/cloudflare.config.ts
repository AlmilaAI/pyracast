import { bindings, defineConfig } from "cf/config";
import * as entrypoint from "./worker.js" with { type: "cf-worker" };

export default defineConfig({
  worker: {
    name: "mail-policy",
    entrypoint,
    compatibilityDate: "2026-12-15",
    domains: ["mta-sts.pyracast.app"],
    env: { REPORTS: bindings.kv({ id: "a1428461fc664a638b43a90e51c0aafc" }) },
  },
});
