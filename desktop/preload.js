// Gives app/page.html the same window.pywebview.api it uses in the Python window, and nothing else.
const { contextBridge, ipcRenderer } = require("electron");

const methods = ["login", "models", "create_agent", "change_model", "status", "pause", "resume", "retry",
  "disconnect"];

contextBridge.exposeInMainWorld("pywebview", {
  api: Object.fromEntries(methods.map((name) => [name, (...args) => ipcRenderer.invoke("call", name, args)])),
});
window.addEventListener("DOMContentLoaded", () => window.dispatchEvent(new Event("pywebviewready")));
