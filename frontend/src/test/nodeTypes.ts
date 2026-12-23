// SPDX-License-Identifier: Apache-2.0
// Generated, do not edit: the flow plugin's node types as GET /api/v1/node-types serves them, written by
// backend/src/dewpoint/apps/api/node_types_fixture.py. Write it again from backend/ with
// `uv run dewpoint plugins node-types-fixture > ../frontend/src/test/nodeTypes.ts`.
// Node types no plugin has, made up for tests, are in madeUpTypes.ts.
import type { NodeType } from "../lib/workflows";

export const DELAY: NodeType = {
  "ref": "flow.delay@1",
  "type": "flow.delay",
  "version": 1,
  "kind": "control",
  "title": "Delay",
  "description": "",
  "icon": "timer",
  "ports": [
    "out"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "DelayConfig",
    "required": [
      "duration_s"
    ],
    "properties": {
      "duration_s": {
        "type": "integer",
        "title": "Duration, in seconds",
        "maximum": 2592000,
        "minimum": 0
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const FAIL: NodeType = {
  "ref": "flow.fail@1",
  "type": "flow.fail",
  "version": 1,
  "kind": "control",
  "title": "Fail",
  "description": "Ends the run as failed.",
  "icon": "alert",
  "ports": [],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "FailConfig",
    "required": [
      "message"
    ],
    "properties": {
      "message": {
        "type": "string",
        "title": "Message",
        "maxLength": 500,
        "minLength": 1
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const FILTER: NodeType = {
  "ref": "flow.filter@1",
  "type": "flow.filter",
  "version": 1,
  "kind": "control",
  "title": "Filter",
  "description": "Keeps the items for which the predicate holds. Each item is a separate evaluation.",
  "icon": "filter",
  "ports": [
    "out"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "FilterConfig",
    "required": [
      "items",
      "predicate"
    ],
    "properties": {
      "items": {
        "type": "array",
        "items": {},
        "title": "Items"
      },
      "predicate": {
        "type": "boolean",
        "title": "Keep an item when",
        "x-widget": "cel",
        "x-dewpoint-kinds": [
          "cel"
        ]
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "FilterOutput",
    "required": [
      "items",
      "count"
    ],
    "properties": {
      "count": {
        "type": "integer",
        "title": "Count"
      },
      "items": {
        "type": "array",
        "items": {},
        "title": "Items"
      }
    },
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const IF: NodeType = {
  "ref": "flow.if@1",
  "type": "flow.if",
  "version": 1,
  "kind": "control",
  "title": "If",
  "description": "Continues on `true` or `false`.",
  "icon": "branch",
  "ports": [
    "true",
    "false"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "IfConfig",
    "required": [
      "condition"
    ],
    "properties": {
      "condition": {
        "type": "boolean",
        "title": "Condition",
        "x-widget": "cel"
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const LOOP: NodeType = {
  "ref": "flow.loop@1",
  "type": "flow.loop",
  "version": 1,
  "kind": "control",
  "title": "Loop",
  "description": "Runs the `body` region once per item, then continues on `done`.",
  "icon": "repeat",
  "ports": [
    "body",
    "done"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "LoopConfig",
    "required": [
      "items"
    ],
    "properties": {
      "items": {
        "type": "array",
        "items": {},
        "title": "Items"
      },
      "collect": {
        "title": "Output for each item",
        "default": null
      },
      "item_cap": {
        "type": "integer",
        "title": "Items, at most",
        "default": 10000,
        "maximum": 10000,
        "minimum": 1,
        "x-dewpoint-literal": true
      },
      "concurrency": {
        "type": "integer",
        "title": "Items at a time, at most",
        "default": 1,
        "maximum": 10,
        "minimum": 1,
        "x-dewpoint-literal": true
      },
      "on_item_error": {
        "enum": [
          "stop",
          "continue"
        ],
        "type": "string",
        "title": "When an item fails",
        "default": "stop",
        "x-dewpoint-literal": true
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "$defs": {
      "LoopFailure": {
        "type": "object",
        "title": "LoopFailure",
        "required": [
          "index",
          "code",
          "message"
        ],
        "properties": {
          "code": {
            "type": "string",
            "title": "Code"
          },
          "index": {
            "type": "integer",
            "title": "Index"
          },
          "message": {
            "type": "string",
            "title": "Message"
          }
        },
        "additionalProperties": false
      }
    },
    "title": "LoopOutput",
    "required": [
      "items",
      "failures",
      "count"
    ],
    "properties": {
      "count": {
        "type": "integer",
        "title": "Count"
      },
      "items": {
        "type": "array",
        "items": {},
        "title": "Items"
      },
      "failures": {
        "type": "array",
        "items": {
          "$ref": "#/$defs/LoopFailure"
        },
        "title": "Failures"
      }
    },
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const RUN_WORKFLOW: NodeType = {
  "ref": "flow.run_workflow@1",
  "type": "flow.run_workflow",
  "version": 1,
  "kind": "control",
  "title": "Run workflow",
  "description": "Runs another workflow's version pinned at publish, and returns its outputs.",
  "icon": "workflow",
  "ports": [
    "out"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "RunWorkflowConfig",
    "required": [
      "workflow_id"
    ],
    "properties": {
      "input": {
        "type": "object",
        "title": "Input",
        "additionalProperties": true
      },
      "workflow_id": {
        "type": "string",
        "title": "Workflow",
        "format": "uuid",
        "x-dewpoint-literal": true
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "OpenOutput",
    "properties": {},
    "description": "Output whose fields are defined per step (sub-flow outputs, transform fields).",
    "additionalProperties": true
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const SET_VARIABLES: NodeType = {
  "ref": "flow.set_variables@1",
  "type": "flow.set_variables",
  "version": 1,
  "kind": "control",
  "title": "Set variables",
  "description": "",
  "icon": "variable",
  "ports": [
    "out"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "SetVariablesConfig",
    "required": [
      "assignments"
    ],
    "properties": {
      "assignments": {
        "type": "object",
        "title": "Variables",
        "maxProperties": 50,
        "minProperties": 1,
        "additionalProperties": true
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const STOP: NodeType = {
  "ref": "flow.stop@1",
  "type": "flow.stop",
  "version": 1,
  "kind": "control",
  "title": "Stop",
  "description": "Ends the run as succeeded.",
  "icon": "stop",
  "ports": [],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const SWITCH: NodeType = {
  "ref": "flow.switch@1",
  "type": "flow.switch",
  "version": 1,
  "kind": "control",
  "title": "Switch",
  "description": "Continues on the first case whose condition holds, otherwise on `default`.",
  "icon": "switch",
  "ports": [
    "default"
  ],
  "dynamic_ports": "cases",
  "config_schema": {
    "type": "object",
    "$defs": {
      "SwitchCase": {
        "type": "object",
        "title": "SwitchCase",
        "required": [
          "port",
          "when"
        ],
        "properties": {
          "port": {
            "type": "string",
            "title": "Port name",
            "pattern": "^[a-z][a-z0-9_]{0,30}$",
            "x-dewpoint-literal": true
          },
          "when": {
            "type": "boolean",
            "title": "Condition",
            "x-widget": "cel"
          }
        },
        "additionalProperties": false
      }
    },
    "title": "SwitchConfig",
    "required": [
      "cases"
    ],
    "properties": {
      "cases": {
        "type": "array",
        "items": {
          "$ref": "#/$defs/SwitchCase"
        },
        "title": "Cases",
        "maxItems": 20,
        "minItems": 1
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const TRANSFORM: NodeType = {
  "ref": "flow.transform@1",
  "type": "flow.transform",
  "version": 1,
  "kind": "control",
  "title": "Transform",
  "description": "Builds an object from values, references and expressions.",
  "icon": "transform",
  "ports": [
    "out"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "TransformConfig",
    "required": [
      "fields"
    ],
    "properties": {
      "fields": {
        "type": "object",
        "title": "Fields",
        "maxProperties": 100,
        "minProperties": 1,
        "additionalProperties": true
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "OpenOutput",
    "properties": {},
    "description": "Output whose fields are defined per step (sub-flow outputs, transform fields).",
    "additionalProperties": true
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

export const WAIT_UNTIL: NodeType = {
  "ref": "flow.wait_until@1",
  "type": "flow.wait_until",
  "version": 1,
  "kind": "control",
  "title": "Wait until",
  "description": "",
  "icon": "calendar-clock",
  "ports": [
    "out"
  ],
  "dynamic_ports": null,
  "config_schema": {
    "type": "object",
    "title": "WaitUntilConfig",
    "required": [
      "until"
    ],
    "properties": {
      "until": {
        "type": "string",
        "title": "Date and time",
        "format": "date-time"
      }
    },
    "additionalProperties": false
  },
  "output_schema": {
    "type": "object",
    "title": "Empty",
    "properties": {},
    "additionalProperties": false
  },
  "options": [],
  "side_effect": "none",
  "credentials": [],
  "capabilities": [],
  "retry": {
    "max_attempts": 3,
    "initial_interval_s": 1.0,
    "backoff": 2.0,
    "max_interval_s": 60.0,
    "non_retryable": []
  },
  "timeout_s": 60.0
};

/** Every one of them, as the palette lists them. */
export const FLOW: NodeType[] = [DELAY, FAIL, FILTER, IF, LOOP, RUN_WORKFLOW, SET_VARIABLES, STOP, SWITCH, TRANSFORM, WAIT_UNTIL];
