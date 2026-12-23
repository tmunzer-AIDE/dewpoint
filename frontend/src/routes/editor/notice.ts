// SPDX-License-Identifier: Apache-2.0
/** What the editor says in the band under its toolbar: a refusal (an alert) or a word on what it did, with at most
 * one thing to do about it. */
export type Notice = { tone: "danger" | "info"; text: string; action?: { label: string; run: () => void } };
