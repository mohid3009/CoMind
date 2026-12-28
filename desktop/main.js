// The Electron window. It shows ui/index.html, and passes the page's calls to app/bridge.py, which holds
// the keys and runs the agent. The page gets no Node, no files and no other addresses.
const { app, BrowserWindow, dialog, ipcMain } = require("electron");
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const readline = require("readline");
const { pathToFileURL } = require("url");

const root = path.join(__dirname, "..");
const page = path.join(__dirname, "ui", "index.html");
const methods = ["state", "login", "signup", "logout", "overview", "models", "create_agent", "change_model", "pause",
  "resume", "retry", "remove", "profile"];
const waiting = new Map();
let python, next = 0, window;

function findPython() {
  const local = path.join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  return process.env.COMIND_PYTHON || (fs.existsSync(local) ? local : "python");
}

// The installed app carries its own Python program; from the source it uses the repository's Python.
function bridge() {
  if (app.isPackaged) {
    const folder = path.join(process.resourcesPath, "bridge");
    return [path.join(folder, "comind-bridge.exe"), [], folder];
  }
  return [findPython(), ["-m", "app.bridge"], root];
}

function fail(why) {
  for (const { reject } of waiting.values()) reject(new Error(why));
  waiting.clear();
  python = null;
}

function startPython() {
  const [program, args, cwd] = bridge();
  python = spawn(program, args, { cwd, stdio: ["pipe", "pipe", app.isPackaged ? "ignore" : "inherit"],
    windowsHide: true });
  python.on("error", (error) => {
    fail("no Python");
    dialog.showErrorBox("CoMind", `Could not start Python (${error.code}). See README.md, "Desktop app".`);
  });
  python.on("exit", () => fail("Python stopped"));
  readline.createInterface({ input: python.stdout }).on("line", (line) => {
    const reply = JSON.parse(line);
    const call = waiting.get(reply.id);
    if (!call) return;
    waiting.delete(reply.id);
    if ("error" in reply) call.reject(new Error(reply.error));
    else call.resolve(reply.result);
  });
}

function ask(method, args = []) {
  return new Promise((resolve, reject) => {
    if (!python) return reject(new Error("Python is not running"));
    waiting.set(++next, { resolve, reject });
    python.stdin.write(JSON.stringify({ id: next, method, args }) + "\n");
  });
}

function open() {
  window = new BrowserWindow({
    title: "CoMind", width: 1200, height: 820, minWidth: 420, minHeight: 560, backgroundColor: "#0b0b0c",
    autoHideMenuBar: true,
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, sandbox: true,
      nodeIntegration: false },
  });
  window.webContents.on("will-navigate", (event) => event.preventDefault());
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.session.setPermissionRequestHandler((contents, permission, decide) => decide(false));

  let closing = false;
  window.on("close", async (event) => {
    if (closing) return;
    event.preventDefault();
    const busy = await ask("busy").catch(() => false);
    if (busy && dialog.showMessageBoxSync(window, {
      type: "warning", buttons: ["Keep open", "Close anyway"], defaultId: 0, cancelId: 0, title: "CoMind",
      message: "A job is in progress. If you don't reopen the app before its deadline, it counts as a failed "
        + "job. Close anyway?",
    }) === 0) return;
    closing = true;
    window.close();
  });
  window.loadFile(page);
}

if (!app.requestSingleInstanceLock()) {
  app.quit();  // one app, one agent
} else {
  app.on("second-instance", () => window && window.focus());
  ipcMain.handle("call", (event, method, args) => {
    if (event.senderFrame.url !== pathToFileURL(page).href || !methods.includes(method)) {
      throw new Error("Not allowed");
    }
    return ask(method, args);
  });
  app.whenReady().then(() => {
    startPython();
    open();
  });
  app.on("window-all-closed", () => {
    if (python) python.stdin.end();  // the agent stops with it
    app.quit();
  });
}
