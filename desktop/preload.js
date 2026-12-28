// Gives the page window.comind: the listed functions of app/desk.py, and nothing else.
const { contextBridge, ipcRenderer } = require("electron");

const methods = ["state", "login", "signup", "logout", "overview", "models", "create_agent", "change_model", "pause",
  "resume", "retry", "remove", "profile"];

contextBridge.exposeInMainWorld("comind",
  Object.fromEntries(methods.map((name) => [name, (...args) => ipcRenderer.invoke("call", name, args)])));
