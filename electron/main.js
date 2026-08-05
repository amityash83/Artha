const { app, BrowserWindow, ipcMain, dialog } = require('electron');
const path = require('path');
const fs = require('fs');
const { spawn } = require('child_process');

let mainWindow = null;
let pyProc = null;

// A repo-root .env is one of several places these vars (and FINANCE_DB_DIR,
// below) can be set — see .env.example. Deliberately setdefault-only: a
// value already present in process.env (set by artha.ps1/artha.sh, a real
// shell export, or Docker Compose) always wins over the file. Mirrors
// backend/db.py's _load_dotenv_defaults() — kept as a plain manual parser
// here too rather than adding a dotenv npm dependency for ~15 lines of logic.
function loadDotEnvDefaults() {
  const dotenvPath = path.join(__dirname, '..', '.env');
  if (!fs.existsSync(dotenvPath)) return;
  try {
    const lines = fs.readFileSync(dotenvPath, 'utf-8').split('\n');
    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line || line.startsWith('#') || !line.includes('=')) continue;
      const eqIdx = line.indexOf('=');
      const key = line.slice(0, eqIdx).trim();
      let value = line.slice(eqIdx + 1).trim();
      if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
        value = value.slice(1, -1);
      }
      if (key && !(key in process.env)) {
        process.env[key] = value;
      }
    }
  } catch (err) {
    console.error(`Failed to read .env at ${dotenvPath}:`, err);
  }
}
loadDotEnvDefaults();

// Configurable so multiple environments (or other local projects) can avoid port
// collisions without editing code — see CLAUDE.md's "Backend port/URL" note.
const BACKEND_PORT = process.env.ARTHA_BACKEND_PORT || '8000';
const FRONTEND_PORT = process.env.ARTHA_FRONTEND_PORT || '5173';

function startBackend() {
  const isDev = !app.isPackaged;
  const isWin = process.platform === 'win32';
  let pythonBin = 'python';

  if (isDev) {
    // venv layout differs by OS: Windows uses Scripts/python.exe, macOS/Linux use bin/python
    pythonBin = isWin
      ? path.join(__dirname, '..', 'venv', 'Scripts', 'python.exe')
      : path.join(__dirname, '..', 'venv', 'bin', 'python');
  } else {
    // If packaged, run the compiled backend binary. PyInstaller's --onedir output names
    // the binary main.exe on Windows and a plain extensionless "main" on macOS/Linux.
    const backendBinName = isWin ? 'main.exe' : 'main';
    pythonBin = path.join(process.resourcesPath, 'backend', 'dist', 'main', backendBinName);
  }

  // Resolve Database directory for portability
  let dbDir = '';
  if (isDev) {
    // Previously hardcoded to <repo>/data unconditionally, ignoring any
    // pre-set FINANCE_DB_DIR (from .env or a real shell export) entirely —
    // now consulted first, same as backend/db.py's get_default_db_dir()
    // already does for every other entry point (uvicorn, run.py, PyInstaller).
    dbDir = process.env.FINANCE_DB_DIR || path.join(__dirname, '..', 'data');
  } else if (isWin) {
    // Windows portable target: electron-builder sets PORTABLE_EXECUTABLE_DIR so the DB
    // can live next to the .exe (e.g., on a USB drive). Fall back to userData if absent.
    dbDir = process.env.PORTABLE_EXECUTABLE_DIR
      ? path.join(process.env.PORTABLE_EXECUTABLE_DIR, 'data')
      : path.join(app.getPath('userData'), 'data');
  } else {
    // macOS/Linux have no "portable executable" concept in electron-builder (dmg/zip/
    // AppImage aren't extracted next to a writable sidecar directory the same way) —
    // always use the OS-standard per-user app data directory.
    dbDir = path.join(app.getPath('userData'), 'data');
  }

  let logStream = null;
  try {
    // Lives under <dbDir>/logs alongside backend.logging_config's
    // artha.log, rather than directly in dbDir, so both this raw stdout/
    // stderr capture and Python's own rotated log end up in one place
    // instead of two different directories. This one is a backstop for
    // anything before Python's logging is configured, or an outright
    // process crash — not removed just because Python now logs too.
    const logsDir = path.join(dbDir, 'logs');
    fs.mkdirSync(logsDir, { recursive: true });
    logStream = fs.createWriteStream(path.join(logsDir, 'electron_backend.log'), { flags: 'w' });
    logStream.write(`[INIT] Spawn backend. Path: ${pythonBin}\n`);
    logStream.write(`[INIT] Cwd: ${isDev ? path.join(__dirname, '..') : path.dirname(pythonBin)}\n`);
    logStream.write(`[INIT] Database Dir: ${dbDir}\n`);
  } catch (err) {
    console.error("Failed to create log stream:", err);
  }

  console.log(`Starting backend server from: ${pythonBin}`);
  console.log(`Database directory set to: ${dbDir}`);

  // Inherit environment variables and inject FINANCE_DB_DIR
  const env = { ...process.env, FINANCE_DB_DIR: dbDir };

  // Start FastAPI using Uvicorn (dev) or direct standalone executable (packaged)
  let args = [];
  if (isDev) {
    args = ['-m', 'uvicorn', 'backend.main:app', '--host', '127.0.0.1', '--port', BACKEND_PORT];
  }

  pyProc = spawn(pythonBin, args, {
    cwd: isDev ? path.join(__dirname, '..') : path.dirname(pythonBin),
    shell: true,
    env: env
  });

  pyProc.stdout.on('data', (data) => {
    const text = data.toString().trim();
    console.log(`[FastAPI] ${text}`);
    if (logStream) logStream.write(`[STDOUT] ${text}\n`);
  });

  pyProc.stderr.on('data', (data) => {
    const text = data.toString().trim();
    console.error(`[FastAPI-Error] ${text}`);
    if (logStream) logStream.write(`[STDERR] ${text}\n`);
  });

  pyProc.on('error', (err) => {
    console.error(`[FastAPI-SpawnError] ${err.message}`);
    if (logStream) logStream.write(`[SPAWN_ERROR] ${err.message}\n`);
  });

  pyProc.on('close', (code) => {
    console.log(`FastAPI process exited with code ${code}`);
    if (logStream) {
      logStream.write(`[EXIT] Process exited with code ${code}\n`);
      logStream.end();
    }
  });
}

function createWindow() {
  const isDev = !app.isPackaged;
  // Window icon (Linux/Windows taskbar — macOS uses the app bundle icon set via
  // electron-builder's build.mac.icon instead, not this option). Same PNG Vite
  // copies from public/ into dist/ at build time.
  const windowIcon = isDev
    ? path.join(__dirname, '..', 'public', 'favicon.png')
    : path.join(__dirname, '..', 'dist', 'favicon.png');

  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    icon: windowIcon,
    webPreferences: {
      nodeIntegration: true,
      contextIsolation: false
    },
    title: "Artha",
    autoHideMenuBar: true,
    backgroundColor: '#07090e',
    show: false // Show only after content is loaded to avoid white flash
  });

  if (isDev) {
    mainWindow.loadURL(`http://localhost:${FRONTEND_PORT}`);
    // Open DevTools in dev mode
    // mainWindow.webContents.openDevTools();
  } else {
    mainWindow.loadFile(path.join(__dirname, '../dist/index.html'));
  }

  mainWindow.once('ready-to-show', () => {
    mainWindow.show();
    triggerAutoBackup('open');
  });

  let isQuitting = false;
  mainWindow.on('close', (e) => {
    if (!isQuitting) {
      e.preventDefault();
      triggerAutoBackup('close', () => {
        isQuitting = true;
        app.quit();
      });
    }
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

// MMEx-Style Auto-Backup trigger
function triggerAutoBackup(trigger, callback) {
  const { net } = require('electron');
  const req = net.request({
    method: 'POST',
    protocol: 'http:',
    hostname: '127.0.0.1',
    port: BACKEND_PORT,
    path: `/api/backup/auto-run?trigger=${trigger}`
  });
  let called = false;
  const done = () => {
    if (!called) {
      called = true;
      if (callback) callback();
    }
  };
  
  req.on('response', (response) => {
    console.log(`[Backup] Auto backup on ${trigger} completed.`);
    done();
  });
  req.on('error', (err) => {
    console.error(`[Backup] Auto backup on ${trigger} failed:`, err);
    done();
  });
  req.end();
  
  // Timeout fallback
  setTimeout(done, 1500);
}

// IPC Channel to show native Save / Open File dialogs
ipcMain.handle('select-db-file', async (event, mode) => {
  if (!mainWindow) return null;
  
  const options = {
    title: mode === 'create' ? 'Create New Database File' : 'Open Existing Database File',
    filters: [{ name: 'SQLite Database (*.db)', extensions: ['db', 'sqlite'] }]
  };

  let result;
  if (mode === 'create') {
    result = await dialog.showSaveDialog(mainWindow, {
      ...options,
      defaultPath: 'finance.db'
    });
  } else {
    result = await dialog.showOpenDialog(mainWindow, {
      ...options,
      properties: ['openFile']
    });
  }

  if (result.canceled) return null;
  
  if (mode === 'create') {
    return result.filePath;
  } else {
    return result.filePaths[0];
  }
});

app.on('ready', () => {
  startBackend();
  // Wait 1.5 seconds for FastAPI server to boot up before opening React window
  setTimeout(createWindow, 1500);
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

app.on('will-quit', () => {
  if (pyProc) {
    console.log('Terminating FastAPI server...');
    // taskkill is Windows-only; on macOS/Linux the exec() call below fails immediately
    // (no such binary), which is expected — the err-callback SIGKILL fallback is the
    // actual macOS/Linux shutdown path. Already cross-platform-correct, no branch needed.
    const { exec } = require('child_process');
    exec(`taskkill /pid ${pyProc.pid} /t /f`, (err) => {
      if (err) {
        pyProc.kill('SIGKILL');
      }
    });
  }
});

process.on('exit', () => {
  if (pyProc) {
    pyProc.kill('SIGKILL');
  }
});
