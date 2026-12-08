// ESLint's recommended rules over every JavaScript file the repository tracks (run on the commit
// copy in lint/head). The page's scripts are browser scripts; .mjs, tests and tooling are Node modules.
import js from "@eslint/js";
import globals from "globals";

// AGENTS.md rule 4: the page reaches the program only through its transport (ed-core.js: the
// socket and EdShell.request)
const TRANSPORT = ["fetch", "XMLHttpRequest", "EventSource", "WebSocket"].map((name) => ({
  name,
  message: "the page's one transport is ed-core.js (EdShell.request)",
}));
// AGENTS.md rule 4: the page reads no clock, and only its one formatter (ed-format.js) turns a
// served value into text, with Date and Intl
const FORMAT = "**/static/js/ed-format.js";
const TIME = ["Date", "Intl"].map((name) => ({
  name,
  message: "a served value becomes text in ed-format.js, the page's one formatter",
}));
const CLOCK = [{ object: "Date", property: "now", message: "the page reads no clock (rule 11)" }];
// AGENTS.md rule 4: the page computes no number it shows; its drawing math (where a value is
// placed, how long or dark it is drawn) is the drawing module's (ed-draw.js) and the chart's
// (ed-tv-chart.js), and every other page script draws what is served
const DRAWING = ["**/static/js/ed-draw.js", "**/static/js/ed-tv-chart.js"];
const MATH = [{ name: "Math", message: "drawing math is ed-draw.js's; a shown number is served" }];
const WAIT = "a test waits on its cause (the frame the change sends), never a timer";
const ORDERS = ["sort", "reduce"].map((name) => ({
  selector: `CallExpression[callee.property.name='${name}']`,
  message: `.${name}( on the page: the program serves the rows in order and every total`,
}));

export default [
  { ignores: ["**/static/vendor/**", "**/node_modules/**"] },
  js.configs.recommended,
  // ESLint's names, a property exempt, as Schwab spells its fields (AGENTS.md rule 2); a function
  // over complexity 10 is a warning, never an error: the census lists it for a person to judge
  // (AGENTS.md, Fix what you find; census.py MCCABE_DEFAULT)
  {
    rules: {
      camelcase: ["error", { properties: "never", ignoreDestructuring: true }],
      complexity: ["warn", 10],
    },
  },
  {
    files: ["**/static/**/*.js"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "script",
      globals: { ...globals.browser },
    },
  },
  {
    files: ["**/static/**/*.js"],
    ignores: ["**/static/js/ed-core.js", FORMAT, ...DRAWING],
    rules: {
      "no-restricted-globals": ["error", ...TRANSPORT, ...TIME, ...MATH],
      "no-restricted-syntax": ["error", ...ORDERS],
    },
  },
  {
    files: [FORMAT],
    rules: {
      "no-restricted-globals": ["error", ...TRANSPORT, ...MATH],
      "no-restricted-properties": ["error", ...CLOCK],
      "no-restricted-syntax": ["error", ...ORDERS],
    },
  },
  {
    files: ["**/static/js/ed-core.js"],
    rules: {
      "no-restricted-globals": ["error", ...TIME, ...MATH],
      "no-restricted-syntax": ["error", ...ORDERS],
    },
  },
  {
    files: DRAWING,
    rules: { "no-restricted-globals": ["error", ...TRANSPORT, ...TIME] },
  },
  {
    files: ["**/*.mjs", "**/tests/**/*.js", "**/scripts/**/*.js", "**/*.config.{js,mjs,cjs}"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "module",
      globals: { ...globals.node, ...globals.browser },
    },
  },
  // .claude/rules/tests.md: a browser test shows a thing by its cause, never by a timer
  {
    files: ["**/tests/e2e/**/*.js"],
    rules: {
      "no-restricted-globals": ["error", { name: "setTimeout", message: WAIT }],
      "no-restricted-properties": ["error", { property: "waitForTimeout", message: WAIT }],
    },
  },
  {
    files: ["**/tools/**/*.js"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "commonjs",
      globals: { ...globals.node },
    },
  },
];
