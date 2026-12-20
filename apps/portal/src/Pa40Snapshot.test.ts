import { describe, expect, it } from "vitest";
import { splitAddress, splitName } from "./Pa40Snapshot";

describe("PA-40 field splitting", () => {
  it("splits a one-line W-2 address into PA-40 address fields", () => {
    expect(splitAddress("221B Baker Street, London, PA 18042")).toEqual({
      line1: "221B Baker Street", line2: "", city: "London", state: "PA", zip: "18042",
    });
  });

  it("splits a one-line address that has no comma before the city", () => {
    expect(splitAddress("221B BAKER STREET LONDON, PA 18042")).toEqual({
      line1: "221B BAKER STREET", line2: "", city: "LONDON", state: "PA", zip: "18042",
    });
    expect(splitAddress("12 Main St New Hope PA 18938")).toMatchObject({ line1: "12 Main St", city: "New Hope" });
  });

  it("splits a multi-line address", () => {
    expect(splitAddress("221B Baker Street\nApt 2\nLondon PA 18042-1234")).toEqual({
      line1: "221B Baker Street", line2: "Apt 2", city: "London", state: "PA", zip: "18042-1234",
    });
  });

  it("keeps an unparseable address on line 1", () => {
    expect(splitAddress("Somewhere")).toMatchObject({ line1: "Somewhere", city: "", zip: "" });
  });

  it("splits first and last name", () => {
    expect(splitName("JOHN H WATSON")).toEqual({ first: "JOHN H", last: "WATSON" });
    expect(splitName("")).toEqual({ first: "", last: "" });
  });
});
