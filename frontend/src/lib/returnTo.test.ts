// SPDX-License-Identifier: Apache-2.0
import { expect, it } from "vitest";
import * as returnTo from "./returnTo";

it("keeps the consent page's address, its query as it was", () => {
  const address = "/oauth/authorize?client_id=https%3A%2F%2Fclaude.ai%2Fc&state=a%2Bb";
  expect(returnTo.safe(address)).toBe(address);
});

it.each([
  "https://evil.example/", "https://evil.example/oauth/authorize?a=1", "//evil.example", "//evil.example/oauth/authorize?a=1",
  "/\\evil.example", "/\\/evil.example/oauth/authorize?a=1", "\\\\evil.example", "javascript:alert(1)", "/tenants",
  "/oauth/authorize", "/oauth/authorize/../", "/oauth/authorize/../../tenants?a=1", "/oauth/authorizeevil?a=1",
  "/oauth/../oauth/authorize?a=1", "/OAuth/authorize?a=1", " /oauth/authorize?a=1", "\t/oauth/authorize?a=1", "oauth/authorize?a=1",
  "/login?return=/oauth/authorize?a=1", "",
])("refuses %j", (value) => {  // prettier-ignore
  expect(returnTo.safe(value)).toBeNull();
});

it("refuses an absent value", () => {
  expect(returnTo.safe(null)).toBeNull();
});

it("reads a sign-in page's search, dropping an address that isn't the consent page's", () => {
  expect(returnTo.validateSearch({ return: "/oauth/authorize?a=1", other: "x" })).toEqual({ return: "/oauth/authorize?a=1" });
  expect(returnTo.validateSearch({ return: "https://evil.example" })).toEqual({});
  expect(returnTo.validateSearch({ return: ["/oauth/authorize?a=1"] })).toEqual({});
  expect(returnTo.validateSearch({})).toEqual({});
});
