import { describe, expect, it } from "vitest";
import { trackTitle } from "./trackTitle";

describe("trackTitle", () => {
  it("appends the version in parentheses", () => {
    expect(trackTitle({ name: "Ghost", version: "Extended Mix" })).toBe(
      "Ghost (Extended Mix)",
    );
  });

  it("returns the bare name when there is no version", () => {
    expect(trackTitle({ name: "Ghost" })).toBe("Ghost");
    expect(trackTitle({ name: "Ghost", version: null })).toBe("Ghost");
  });

  it("ignores a blank version", () => {
    expect(trackTitle({ name: "Ghost", version: "  " })).toBe("Ghost");
  });
});
