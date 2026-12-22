// SPDX-License-Identifier: Apache-2.0
import { expect, it } from "vitest";
import { fieldsOf, sentValues, startValues, summary } from "./connectionForm";

const SYSLOG = {
  type: "object",
  required: ["host", "port"],
  properties: {
    host: { type: "string", title: "Receiver", description: "Its host name, e.g. logs.example.com." },
    port: { type: "integer", title: "Port", minimum: 1 },
    transport: { type: "string", title: "Transport", enum: ["tls", "udp", "tcp"], default: "tls" },
    hostname: { anyOf: [{ type: "string", maxLength: 255 }, { type: "null" }], default: null, title: "Hostname" },
  },
};
const MIST = {
  type: "object",
  required: ["cloud", "org_id"],
  properties: {
    cloud: { type: "string", title: "Mist cloud", enum: ["global_01", "emea_01"] },
    org_id: { type: "string", format: "uuid", title: "Organization ID" },
  },
};

it("reads a schema's properties as fields, the required ones first, with titles, hints and kinds", () => {
  const fields = fieldsOf(SYSLOG);
  expect(fields.map((f) => [f.name, f.label, f.kind, f.required])).toEqual([
    ["host", "Receiver", "text", true],
    ["port", "Port", "integer", true],
    ["transport", "Transport", "choice", false],
    ["hostname", "Hostname", "text", false],
  ]);
  expect(fields[0]?.hint).toBe("Its host name, e.g. logs.example.com.");
  expect(fields[2]?.options).toEqual(["tls", "udp", "tcp"]);
});

it("starts on defaults, a required choice on its first value, and on stored values when editing", () => {
  expect(startValues(fieldsOf(SYSLOG))).toEqual({ host: "", port: "", transport: "tls", hostname: "" });
  expect(startValues(fieldsOf(MIST))).toEqual({ cloud: "global_01", org_id: "" });
  expect(startValues(fieldsOf(SYSLOG), { host: "logs.example.com", port: 6514, hostname: null })).toEqual({
    host: "logs.example.com", port: "6514", transport: "tls", hostname: "",
  });
});

it("sends filled fields only, a whole number as a number", () => {
  const sent = sentValues(fieldsOf(SYSLOG), { host: " logs.example.com ", port: "6514", transport: "udp", hostname: "" });
  expect(sent).toEqual({ host: "logs.example.com", port: 6514, transport: "udp" });
  // What isn't a whole number goes as typed: the server refuses it and names the field
  expect(sentValues(fieldsOf(SYSLOG), { host: "h", port: "six" })).toEqual({ host: "h", port: "six" });
});

it("says a connection's required values in a row, each as the caller shows it", () => {
  const shown = (field: string, value: string) => (field === "cloud" ? "api.eu.mist.com" : value);
  expect(summary(fieldsOf(MIST), { cloud: "emea_01", org_id: "6a1f" }, shown)).toBe("api.eu.mist.com · 6a1f");
  expect(summary(fieldsOf({ type: "object", properties: {} }), {}, shown)).toBe("");
});

it("puts required fields before optional ones, each group in the schema's order", () => {
  const schema = { type: "object", required: ["b", "d"], properties: { a: {}, b: {}, c: {}, d: {} } };
  expect(fieldsOf(schema).map((f) => f.name)).toEqual(["b", "d", "a", "c"]);
});

it("reads nothing from what isn't a schema", () => {
  expect(fieldsOf(null)).toEqual([]);
  expect(fieldsOf({})).toEqual([]);
});
