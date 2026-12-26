/**
 * Joshu IDE Companion Extension
 *
 * 1. Finds the Joshu session running for this workspace (its IDE server)
 * 2. Sends editor context (active file, cursor, selection) to it
 * 3. Shows the edits Joshu wants to make as native diffs, with Accept / Reject
 */

import * as vscode from 'vscode';
import * as http from 'http';
import * as fs from 'fs';
import * as path from 'path';
import * as os from 'os';

interface ServerInfo {
  port: number;
  token: string;
  workspace_path?: string;
  workspacePath?: string;
  pid?: number;
}

interface IdeContext {
  workspace_path: string;
  recent_files: { path: string; language: string; is_active: boolean }[];
  active_file: string | null;
  cursor_position: { line: number; column: number } | null;
  selected_text: string;
}

interface ProposalSummary {
  proposal_id: string;
  file_path: string;
  description: string;
  status: string;
}

interface Proposal extends ProposalSummary {
  original_content: string;
  proposed_content: string;
}

const DIFF_SCHEME = 'joshu-diff';
const POLL_MS = 1000;
const DEFAULT_AUTO_CONNECT = true;
const DEFAULT_SERVER_PORT = 0;
const DEFAULT_CONTEXT_LIMIT = 16384;
const DEFAULT_RECENT_FILES_LIMIT = 10;

interface ExtensionConfig {
  autoConnect: boolean;
  serverPort: number;
  contextLimit: number;
  recentFilesLimit: number;
}

function getConfig(): ExtensionConfig {
  const config = vscode.workspace.getConfiguration('joshu');
  const rawPort = config.get<number>('serverPort', DEFAULT_SERVER_PORT);
  const rawContextLimit = config.get<number>('contextLimit', DEFAULT_CONTEXT_LIMIT);
  const rawRecentFilesLimit = config.get<number>('recentFilesLimit', DEFAULT_RECENT_FILES_LIMIT);
  return {
    autoConnect: config.get<boolean>('autoConnect', DEFAULT_AUTO_CONNECT),
    serverPort: Number.isFinite(rawPort) && rawPort > 0 ? Math.floor(rawPort) : DEFAULT_SERVER_PORT,
    contextLimit:
      Number.isFinite(rawContextLimit) && rawContextLimit >= 0
        ? Math.floor(rawContextLimit)
        : DEFAULT_CONTEXT_LIMIT,
    recentFilesLimit:
      Number.isFinite(rawRecentFilesLimit) && rawRecentFilesLimit >= 0
        ? Math.floor(rawRecentFilesLimit)
        : DEFAULT_RECENT_FILES_LIMIT,
  };
}

let serverInfo: ServerInfo | null = null;
let recentFiles: string[] = [];
let pollTimer: NodeJS.Timeout | undefined;
let contextTimer: NodeJS.Timeout | undefined;
let polling = false;
// Proposals shown in the editor, by id
const shown = new Map<string, Proposal>();
// Text of the virtual documents the diff views show
const documents = new Map<string, string>();
let currentProposal: string | null = null;

class DiffContentProvider implements vscode.TextDocumentContentProvider {
  provideTextDocumentContent(uri: vscode.Uri): string {
    return documents.get(uri.toString()) ?? '';
  }
}

export function activate(context: vscode.ExtensionContext) {
  const { autoConnect } = getConfig();

  context.subscriptions.push(
    vscode.workspace.registerTextDocumentContentProvider(DIFF_SCHEME, new DiffContentProvider()),
    vscode.window.onDidChangeActiveTextEditor(onActiveEditorChange),
    vscode.window.onDidChangeTextEditorSelection(scheduleContextUpdate),
    vscode.workspace.onDidOpenTextDocument(onDocumentOpen),
    vscode.commands.registerCommand('joshu.run', runJoshu),
    vscode.commands.registerCommand('joshu.sendSelection', sendSelection),
    vscode.commands.registerCommand('joshu.showStatus', showStatus),
    vscode.commands.registerCommand('joshu.acceptDiff', () => answerCurrent('accept')),
    vscode.commands.registerCommand('joshu.rejectDiff', () => answerCurrent('reject')),
    {
      dispose: () => {
        if (contextTimer) {
          clearTimeout(contextTimer);
          contextTimer = undefined;
        }
      },
    }
  );

  if (autoConnect) {
    discoverServer();
    pollTimer = setInterval(pollProposals, POLL_MS);
    context.subscriptions.push({
      dispose: () => {
        if (pollTimer) {
          clearInterval(pollTimer);
          pollTimer = undefined;
        }
      },
    });
    updateContext();
  }
}

export function deactivate() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = undefined;
  }
  if (contextTimer) {
    clearTimeout(contextTimer);
    contextTimer = undefined;
  }
}

// ------------------------------------------------------------------ server

function samePath(a: string, b: string): boolean {
  const norm = (p: string) => path.resolve(p).replace(/[\\/]+$/, '');
  return process.platform === 'win32'
    ? norm(a).toLowerCase() === norm(b).toLowerCase()
    : norm(a) === norm(b);
}

function processAlive(pid?: number): boolean {
  if (!pid) {
    return true;
  }
  try {
    process.kill(pid, 0);
    return true;
  } catch (e: any) {
    return e?.code === 'EPERM';
  }
}

/** The newest live Joshu server, preferring configured port then this workspace. */
function discoverServer(): void {
  const tmpDir = os.tmpdir();
  const workspace = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ?? '';
  const preferredPort = getConfig().serverPort;
  let best: {
    info: ServerInfo;
    mtime: number;
    matchesPort: boolean;
    matchesWorkspace: boolean;
  } | null = null;
  try {
    for (const file of fs.readdirSync(tmpDir)) {
      if (!file.startsWith('joshu-ide-server-') || !file.endsWith('.json')) {
        continue;
      }
      try {
        const full = path.join(tmpDir, file);
        const info = JSON.parse(fs.readFileSync(full, 'utf-8')) as ServerInfo;
        if (!processAlive(info.pid)) {
          continue;
        }
        const root = info.workspace_path || info.workspacePath || '';
        const matchesPort = preferredPort > 0 && info.port === preferredPort;
        const matchesWorkspace = !!workspace && !!root && samePath(root, workspace);
        const mtime = fs.statSync(full).mtimeMs;
        if (
          !best ||
          (matchesPort && !best.matchesPort) ||
          (matchesPort === best.matchesPort && matchesWorkspace && !best.matchesWorkspace) ||
          (matchesPort === best.matchesPort &&
            matchesWorkspace === best.matchesWorkspace &&
            mtime > best.mtime)
        ) {
          best = { info, mtime, matchesPort, matchesWorkspace };
        }
      } catch {
        // unreadable or half-written: skip it
      }
    }
  } catch (e) {
    console.error('Joshu: error looking for a server:', e);
  }
  serverInfo = best ? best.info : null;
}

function request(
  method: 'GET' | 'POST',
  endpoint: string,
  data?: unknown
): Promise<{ status: number; body: any }> {
  return new Promise((resolve, reject) => {
    if (!serverInfo) {
      discoverServer();
    }
    const info = serverInfo;
    if (!info) {
      reject(new Error('no Joshu server'));
      return;
    }
    const body = data === undefined ? '' : JSON.stringify(data);
    const req = http.request(
      {
        hostname: '127.0.0.1',
        port: info.port,
        path: endpoint,
        method,
        headers: {
          'Content-Type': 'application/json',
          'Content-Length': Buffer.byteLength(body),
          Authorization: `Bearer ${info.token}`,
        },
        timeout: 5000,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on('data', (chunk: Buffer) => chunks.push(chunk));
        res.on('end', () => {
          if (res.statusCode === 401) {
            serverInfo = null;
          }
          const text = Buffer.concat(chunks).toString('utf-8');
          try {
            resolve({ status: res.statusCode ?? 0, body: text ? JSON.parse(text) : {} });
          } catch (e) {
            reject(e);
          }
        });
      }
    );
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', (e) => {
      serverInfo = null; // look again next time
      reject(e);
    });
    req.end(body);
  });
}

// ----------------------------------------------------------------- context

function buildContext(): IdeContext {
  const { contextLimit, recentFilesLimit } = getConfig();
  const editor = vscode.window.activeTextEditor;
  const workspaceFolder = vscode.workspace.workspaceFolders?.[0];
  let selectedText = '';
  let cursorPosition: { line: number; column: number } | null = null;
  let activeFile: string | null = null;

  if (editor && editor.document.uri.scheme === 'file') {
    activeFile = editor.document.uri.fsPath;
    cursorPosition = {
      line: editor.selection.active.line + 1,
      column: editor.selection.active.character + 1,
    };
    if (!editor.selection.isEmpty) {
      selectedText = editor.document.getText(editor.selection).substring(0, contextLimit);
    }
  }

  return {
    workspace_path: workspaceFolder?.uri.fsPath || '',
    recent_files: recentFiles.slice(0, recentFilesLimit).map((f) => ({
      path: f,
      language: '',
      is_active: f === activeFile,
    })),
    active_file: activeFile,
    cursor_position: cursorPosition,
    selected_text: selectedText,
  };
}

function updateContext(): void {
  request('POST', '/context', buildContext()).catch(() => undefined);
}

function scheduleContextUpdate(): void {
  if (!serverInfo && !getConfig().autoConnect) {
    return;
  }
  if (contextTimer) {
    clearTimeout(contextTimer);
  }
  contextTimer = setTimeout(updateContext, 250);
}

function remember(filePath: string): void {
  const { recentFilesLimit } = getConfig();
  recentFiles = [filePath, ...recentFiles.filter((f) => f !== filePath)].slice(
    0,
    recentFilesLimit
  );
}

function onActiveEditorChange(editor: vscode.TextEditor | undefined): void {
  if (editor && editor.document.uri.scheme === 'file') {
    remember(editor.document.uri.fsPath);
  }
  scheduleContextUpdate();
}

function onDocumentOpen(document: vscode.TextDocument): void {
  if (document.uri.scheme === 'file') {
    remember(document.uri.fsPath);
  }
}

// ------------------------------------------------------------------- diffs

function diffUri(id: string, side: string, filePath: string): vscode.Uri {
  return vscode.Uri.from({
    scheme: DIFF_SCHEME,
    path: `/${id}/${side}/${path.basename(filePath)}`,
  });
}

async function pollProposals(): Promise<void> {
  if (polling) {
    return;
  }
  polling = true;
  try {
    const { status, body } = await request('GET', '/diff/pending');
    if (status !== 200) {
      return;
    }
    const pending = (body.proposals ?? []) as ProposalSummary[];
    const pendingIds = new Set(pending.map((p) => p.proposal_id));
    // Answered in the terminal, withdrawn, or timed out
    for (const id of [...shown.keys()]) {
      if (!pendingIds.has(id)) {
        forget(id);
      }
    }
    for (const summary of pending) {
      if (!shown.has(summary.proposal_id)) {
        await show(summary.proposal_id);
      }
    }
  } catch {
    // no server right now
  } finally {
    polling = false;
  }
}

async function show(id: string): Promise<void> {
  const { status, body } = await request('GET', `/diff/${id}`);
  if (status !== 200) {
    return;
  }
  const proposal = body as Proposal;
  shown.set(id, proposal);
  const left = diffUri(id, 'original', proposal.file_path);
  const right = diffUri(id, 'proposed', proposal.file_path);
  documents.set(left.toString(), proposal.original_content);
  documents.set(right.toString(), proposal.proposed_content);
  currentProposal = id;
  const name = path.basename(proposal.file_path);
  await vscode.commands.executeCommand('vscode.diff', left, right, `Joshu: ${name} (proposed)`, {
    preview: false,
  });
  const choice = await vscode.window.showInformationMessage(
    `Joshu wants to change ${name}.`,
    'Accept',
    'Reject'
  );
  if (choice && shown.has(id)) {
    await answer(id, choice === 'Accept' ? 'accept' : 'reject');
  }
}

async function answer(id: string, verdict: 'accept' | 'reject'): Promise<void> {
  try {
    await request('POST', `/diff/${id}/${verdict}`);
  } catch (e) {
    vscode.window.showWarningMessage(`Joshu: could not send the answer (${e})`);
  }
  forget(id);
}

async function answerCurrent(verdict: 'accept' | 'reject'): Promise<void> {
  const id = currentProposal && shown.has(currentProposal) ? currentProposal : [...shown.keys()][0];
  if (!id) {
    vscode.window.showInformationMessage('Joshu: no change is waiting for review.');
    return;
  }
  await answer(id, verdict);
}

function forget(id: string): void {
  const proposal = shown.get(id);
  shown.delete(id);
  if (currentProposal === id) {
    currentProposal = null;
  }
  if (!proposal) {
    return;
  }
  const uris = ['original', 'proposed'].map((side) => diffUri(id, side, proposal.file_path).toString());
  for (const uri of uris) {
    documents.delete(uri);
  }
  // Close the diff tab
  for (const group of vscode.window.tabGroups.all) {
    for (const tab of group.tabs) {
      const input = tab.input as { modified?: vscode.Uri } | undefined;
      if (input?.modified && uris.includes(input.modified.toString())) {
        vscode.window.tabGroups.close(tab);
      }
    }
  }
}

// ---------------------------------------------------------------- commands

async function runJoshu(): Promise<void> {
  const terminal = vscode.window.createTerminal('Joshu');
  terminal.show();
  terminal.sendText('joshu interactive');
}

async function sendSelection(): Promise<void> {
  const editor = vscode.window.activeTextEditor;
  if (!editor || editor.selection.isEmpty) {
    vscode.window.showWarningMessage('No text selected');
    return;
  }
  updateContext();
  vscode.window.showInformationMessage('Selection sent to Joshu');
}

async function showStatus(): Promise<void> {
  discoverServer();
  if (serverInfo) {
    vscode.window.showInformationMessage(`Joshu: connected (port ${serverInfo.port})`);
  } else {
    vscode.window.showWarningMessage(
      "Joshu: no session found. Run joshu in VS Code's terminal, or /ide enable in a running session."
    );
  }
}
