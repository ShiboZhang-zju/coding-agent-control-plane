/* Transport helpers for Dashboard read-only & authenticated chat APIs. */

import { state } from "./state.js";

export function getJson(path) {
  return fetch(path, {
    method: "GET",
    headers: { Accept: "application/json" },
    cache: "no-store",
    credentials: "omit",
  }).then(function (response) {
    return response.json().catch(function () { return null; }).then(function (body) {
      if (!response.ok) {
        const err = new Error(
          (body && body.error && body.error.message) || ("HTTP " + response.status));
        err.code = (body && body.error && body.error.code) || ("http_" + response.status);
        err.status = response.status;
        throw err;
      }
      return body;
    });
  });
}

export function chatJson(path, options) {
  const opts = options || {};
  const headers = {
    Accept: "application/json",
    Authorization: "Bearer " + state.chat.token,
  };
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  return fetch(path, {
    method: opts.method || "GET",
    headers: headers,
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    cache: "no-store",
    credentials: "omit",
  }).then(function (response) {
    return response.json().catch(function () { return null; }).then(function (body) {
      if (!response.ok) {
        const err = new Error(
          (body && body.error && body.error.message) || ("HTTP " + response.status));
        err.code = (body && body.error && body.error.code) || ("http_" + response.status);
        err.status = response.status;
        throw err;
      }
      return body;
    });
  });
}
