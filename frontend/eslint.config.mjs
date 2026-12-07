import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";

export default defineConfig([
  ...nextVitals,
  {
    rules: {
      "@next/next/no-img-element": "off",
      // eslint-config-next 16 turns on the React Compiler rules from eslint-plugin-react-hooks 7. This app
      // does not use the React Compiler, and the flagged code (mount flags, localStorage hydration, the
      // landing-page SVG path measurement) is deliberate and covered by tests. They are off rather than
      // rewritten in the same change as the framework upgrade; docs/KNOWN_LIMITATIONS.md tracks it.
      "react-hooks/set-state-in-effect": "off",
      "react-hooks/refs": "off",
      "react-hooks/purity": "off",
    },
  },
  globalIgnores([".next/**", "out/**", "build/**", "next-env.d.ts", "test-results/**", "playwright-report/**"]),
]);
