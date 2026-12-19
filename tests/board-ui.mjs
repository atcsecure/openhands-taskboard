// Run with Node, Playwright, Chromium and the Python requirements installed.
// The board runs in a disposable copy on an OS-selected loopback port.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { cp, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { chromium } from 'playwright';

const root = await mkdtemp(join(tmpdir(), 'board-ui-'));
const key = randomBytes(24).toString('hex');
let server, browser;
try {
    for (const path of ['app.py', 'projects.py', 'static']) {
        await cp(new URL('../' + path, import.meta.url), join(root, path), { recursive: true });
    }
    const bootstrap = `
import sqlite3, uvicorn, pathlib
pathlib.Path('data').mkdir()
with sqlite3.connect('data/tasks.db') as db:
    db.executescript("""
        CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE epics (id INTEGER PRIMARY KEY, project_id INTEGER, title TEXT, status TEXT);
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, title TEXT, description TEXT DEFAULT '', status TEXT DEFAULT 'Backlog',
            priority TEXT DEFAULT 'Medium', agent TEXT DEFAULT 'Unassigned', due_date TEXT,
            board TEXT, created_at TEXT DEFAULT '2026-01-01', updated_at TEXT DEFAULT '2026-01-01'
        );
        INSERT INTO tasks (id, title, board) VALUES (1, 'Local task', 'tasks'), (2, 'Remote task', 'Operations');
        INSERT INTO epics VALUES (1, 1, 'Old release', 'Done'), (2, NULL, 'No parent', 'Open');
    """)
    db.executemany("INSERT INTO projects VALUES (?, 'Existing project')", [(n,) for n in range(1, 103)])
uvicorn.run('app:app', host='127.0.0.1', port=0, access_log=False)
`;
    server = spawn(process.env.PYTHON || 'python3', ['-c', bootstrap], {
        cwd: root, env: { PATH: process.env.PATH, TASKBOARD_API_KEY: key, OPENCLAW_TOKEN: '' }
    });
    const origin = await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('Taskboard startup timeout')), 20000);
        server.on('error', reject);
        server.on('exit', () => {
            clearTimeout(timer);
            reject(new Error('Taskboard exited before startup'));
        });
        server.stderr.on('data', chunk => {
            const address = chunk.toString().match(/http:\/\/127\.0\.0\.1:\d+/);
            if (address) {
                clearTimeout(timer);
                resolve(address[0]);
            } else process.stderr.write(chunk);
        });
    });
    browser = await chromium.launch({ executablePath: process.env.QA_CHROMIUM || undefined });
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.setDefaultTimeout(8500);
    await page.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname === '/api/sessions') return route.fulfill({ json: { sessions: [] } });
        return route.continue();
    });
    const button = name => page.getByRole('button', { name, exact: true });
    const field = id => page.locator('#' + id);
    const choice = async (kind, query, name) => {
        await field('choose' + kind).click();
        await field('scopeSearch').fill(query);
        await field('scopeResults').getByRole('button', { name }).click();
    };
    const visible = text => page.getByText(text, { exact: true }).waitFor();
    const saveTask = async () => {
        await field('headerSaveBtn').click();
        await page.locator('#headerSaveBtn.saved').waitFor({ state: 'attached' });
    };
    const fits = () => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);

    await page.goto(origin);
    await field('boardKey').fill(key);
    await button('Connect').click();
    await visible('Local task');
    assert.equal(await page.getByText('Remote task').count(), 0);
    assert(await fits());
    await page.setViewportSize({ width: 1366, height: 768 });
    assert(await field('board').evaluate(board => board.scrollWidth <= board.clientWidth));
    await choice('Project', '#102', /Existing project.*#102/);
    await visible('0 tasks');
    await button('Edit project').click();
    await field('scopeName').fill('Release review');
    await button('Save changes').click();
    await field('projectName').filter({ hasText: 'Release review · #102' }).waitFor();
    await choice('Project', 'All boards', /All boards/);
    await visible('Remote task');
    await choice('Epic', 'Old release', /Old release.*Done/);
    await visible('Done · 0 tasks');
    await choice('Project', 'Operations', /Operations/);
    await visible('Remote task');
    await choice('Epic', '', /Operations/);
    await button('Edit epic').click();
    await field('rollupHint').waitFor();
    await field('scopeName').fill('Existing operations');
    await button('Save changes').click();
    await field('epicName').filter({ hasText: 'Existing operations' }).waitFor();
    await page.getByText('Remote task').click();
    await field('taskStatus').selectOption('Blocked');
    await saveTask();
    await visible('Blocked · 1 task · 1 blocked');
    await page.locator('#taskModal [title="Close"]').click();


    await page.locator('.card').dragTo(page.locator('[data-status="Done"] .column-cards'));
    await visible('Done · 1 task');
    await button('Edit epic').click();
    await field('parentProject').selectOption('102');
    await field('moveHint').waitFor();
    await button('Save changes').click();
    await field('projectName').filter({ hasText: 'Release review · #102' }).waitFor();
    await visible('Remote task');
    await button('New project').click();
    await field('scopeName').fill('Release review');
    await button('Create project').click();
    await visible('0 tasks');
    const created = await field('projectName').textContent();
    assert.match(created, /^Release review · #\d+$/);
    assert.notEqual(created, 'Release review · #102');
    await button('New epic').click();
    assert(await field('rollupHint').isHidden());
    assert(await field('moveHint').isHidden());
    await field('scopeName').fill('Test <JSON> & review');
    await button('Create epic').click();
    await field('epicName').filter({ hasText: 'Test <JSON> & review' }).waitFor();
    await button('+ New Task').click();
    assert.equal(await field('taskProject').locator('option:checked').textContent(), created);
    assert.match(await field('taskEpic').locator('option:checked').textContent(), /Test <JSON> & review/);
    await field('taskTitleInput').fill('Review changelog');
    await page.route('**/api/tasks', route =>
        route.fulfill({ status: 422, json: { detail: 'Unknown epic' } }), { times: 1 });
    await field('headerSaveBtn').click();
    await visible('Unknown epic');
    assert.equal(await field('taskTitleInput').inputValue(), 'Review changelog');
    await saveTask();
    await visible('Review changelog');
    await page.setViewportSize({ width: 390, height: 844 });
    assert(await fits());
    await page.getByText('Review changelog').click();
    await field('taskProject').selectOption('');
    await field('taskEpic').selectOption('2');
    await saveTask();
    await visible('Open · 0 tasks');
    await page.locator('#taskModal [title="Close"]').click();
    await choice('Project', 'All boards', /All boards/);
    await choice('Epic', 'Unassigned', /No parent/);
    await visible('Review changelog');
    assert(await fits());
    await page.reload();
    await field('boardKey').waitFor();
    assert.equal(await field('boardKey').inputValue(), '');
    assert.deepEqual(errors, []);
    console.log('PASS Taskboard upgrade, filters, catalog edits, status rollup, assignment, mobile and interactive sign-in');
} finally {
    await browser?.close();
    if (server?.pid && server.exitCode === null && server.signalCode === null) {
        const stopped = once(server, 'exit');
        server.kill();
        await stopped;
    }
    await rm(root, { recursive: true, force: true });
}
