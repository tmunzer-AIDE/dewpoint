// SPDX-License-Identifier: Apache-2.0
// Connection types as `GET /api/v1/connection-types` lists them, for tests: Mist (a choice, a text field, a secret),
// Slack (a secret alone) and syslog (config alone, with a whole number).
export const MIST_TYPE = {
  key: "mist",
  label: "Juniper Mist",
  config_schema: {
    type: "object",
    required: ["cloud", "org_id"],
    properties: {
      cloud: { type: "string", title: "Mist cloud", enum: ["global_01", "emea_01"] },
      org_id: { type: "string", format: "uuid", title: "Organization ID" },
    },
  },
  secret_fields: ["api_token"],
  secret_schema: {
    type: "object",
    required: ["api_token"],
    properties: { api_token: { type: "string", title: "API token", format: "password" } },
  },
  clouds: { global_01: "api.mist.com", emea_01: "api.eu.mist.com" },
};

export const SLACK_TYPE = {
  key: "slack",
  label: "Slack",
  config_schema: { type: "object", properties: {} },
  secret_fields: ["webhook_url"],
  secret_schema: {
    type: "object",
    required: ["webhook_url"],
    properties: { webhook_url: { type: "string", title: "Webhook URL", format: "password" } },
  },
};

export const SYSLOG_TYPE = {
  key: "syslog",
  label: "Syslog",
  config_schema: {
    type: "object",
    required: ["host", "port"],
    properties: {
      host: { type: "string", title: "Receiver" },
      port: { type: "integer", title: "Port" },
      transport: { type: "string", title: "Transport", enum: ["tls", "udp", "tcp"], default: "tls" },
    },
  },
  secret_fields: [],
  secret_schema: { type: "object", properties: {} },
};
