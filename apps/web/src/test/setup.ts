import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach } from "vitest";

const ACT_WARNING = "not wrapped in act";

let actWarnings: string[] = [];
let originalError = console.error;

beforeEach(() => {
  actWarnings = [];
  originalError = console.error;
  console.error = ((...args: unknown[]) => {
    const message = args.map((arg) => String(arg)).join(" ");
    if (message.includes(ACT_WARNING)) {
      actWarnings.push(message);
      return;
    }
    originalError(...args);
  }) as typeof console.error;
});

afterEach(() => {
  console.error = originalError;
  const warnings = actWarnings;
  actWarnings = [];
  if (warnings.length > 0) {
    throw new Error(
      "React updated state outside act(): this test asserted before an async state " +
        "change settled. Await the interaction (waitFor/findBy*) instead of asserting " +
        `synchronously after it.\n\n${warnings[0]}`,
    );
  }
});

if (!window.matchMedia) {
  window.matchMedia = ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
}

if (!("ResizeObserver" in window)) {
  class RO {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  (window as unknown as { ResizeObserver: typeof RO }).ResizeObserver = RO;
}
