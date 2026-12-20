import assert from "node:assert/strict";
import test from "node:test";

import { dateOptions } from "../src/lib/date-only.ts";

const format = (date, options) => new Date(date).toLocaleDateString("en-US", dateOptions(date, options));

test("a date-only value shows its own day in zones behind and ahead of UTC (#648)", () => {
  for (const timeZone of ["America/Chicago", "Pacific/Pago_Pago", "Pacific/Kiritimati"]) {
    assert.equal(format("2026-12-15", { timeZone }), "12/15/2026");
  }
});

test("timestamps keep the requested zone", () => {
  assert.equal(format("2026-12-15T03:00:00Z", { timeZone: "America/Chicago" }), "12/14/2026");
});
