// Keep the interactive key in this tab's memory. Only send it to the local board API.
const inventory = (() => {
    const el = id => document.getElementById(id);
    const picker = el('picker');
    const editor = el('scopeEditor');
    const login = el('boardLogin');
    let key = '';
    let projects = new Map(), epics = new Map();
    let scope = 'default', selectedEpic = null;
    let generation = 0, editing, choosing, originalAssignment;
    const projectName = id => id == null ? 'Unassigned' : (projects.get(id)?.name || 'Project') + ' · #' + id;
    const epicName = id => (epics.get(id)?.title || 'Epic') + ' · #' + id;

    async function request(path, method = 'GET', body) {
        const headers = { Accept: 'application/json' };
        const credential = key;
        if (credential) headers.Authorization = 'Bearer ' + credential;
        if (body) headers['Content-Type'] = 'application/json';
        const response = await fetch('/api/' + path, {
            method, headers, redirect: 'error', cache: 'no-store',
            body: body && JSON.stringify(body)
        });
        if (response.status === 401 || response.status === 403) {
            // A late response to an earlier request must not invalidate a newer key.
            if (credential !== key) throw new Error('Board access has changed. Retry.');
            if (key) el('loginError').textContent = 'Access denied. Check your interactive key and board access.';
            key = '';
            if (!login.open) login.showModal();
            throw new Error('Taskboard access required.');
        }
        if (!response.ok) {
            const {detail} = await response.json().catch(() => ({}));
            throw new Error(typeof detail === 'string' ? detail : 'Request failed. Check your changes and retry.');
        }
        return response.status === 204 ? null : response.json();
    }

    // A long inventory can change between pages. Never display a mixed revision.
    async function readInventory() {
        let revision;
        async function list(field) {
            const rows = new Map();
            while (true) {
                const page = await request(field + '?limit=100&offset=' + rows.size);
                revision ??= page.revision;
                if (page.revision !== revision || page.offset !== rows.size ||
                    !page[field].length && page.has_more) {
                    throw new Error('Projects changed during refresh. Retry to get the latest list.');
                }
                for (const row of page[field]) {
                    if (rows.has(row.id)) throw new Error('Duplicate IDs in the project inventory.');
                    rows.set(row.id, row);
                }
                if (!page.has_more) {
                    if (rows.size !== page.total) throw new Error('Incomplete inventory. Retry the refresh.');
                    return rows;
                }
            }
        }
        return Promise.all([list('projects'), list('epics')]);
    }

    function loadError(error) {
        el('scopeSummary').textContent = error.message;
        el('scopeRetry').hidden = false;
    }

    async function refresh() {
        const serial = ++generation;
        try {
            const result = await readInventory();
            if (serial !== generation) return;
            [projects, epics] = result;
            if (selectedEpic !== null) {
                const epic = epics.get(selectedEpic);
                selectedEpic = epic?.id ?? null;
                if (epic) scope = epic.project_id ?? 'all';
            }
            if (typeof scope === 'number' && !projects.has(scope)) scope = 'default';
            el('projectTools').disabled = el('epicTools').disabled = el('newTask').disabled = false;
            if (picker.open) showChoices();
            if (login.open) login.close();
            await showBoard();
        } catch (error) {
            if (serial === generation) loadError(error);
        }
    }

    async function showBoard() {
        el('projectName').textContent = scope === 'default' ? 'Default board' :
            scope === 'all' ? 'All boards' : projectName(scope);
        el('epicName').textContent = selectedEpic === null ? 'All epics' : epicName(selectedEpic);
        el('editProject').hidden = typeof scope !== 'number';
        el('editEpic').hidden = selectedEpic === null;
        await loadTasks();
        renderBoard();
    }

    function summary(tasks) {
        const epic = epics.get(selectedEpic);
        const blocked = tasks.filter(t => t.status === 'Blocked').length;
        const parts = [epic?.status, tasks.length + (tasks.length === 1 ? ' task' : ' tasks')];
        if (blocked) parts.push(blocked + ' blocked');
        el('scopeSummary').textContent = parts.filter(Boolean).join(' · ');
        el('scopeRetry').hidden = true;
    }

    function listTasks(agent) {
        const params = new URLSearchParams();
        if (agent) params.set('agent', agent);
        if (typeof scope === 'number') params.set('project_id', scope);
        if (scope === 'all') params.set('all_boards', 'true');
        if (selectedEpic !== null) params.set('epic_id', selectedEpic);
        return request('tasks?' + params);
    }

    function cardLabel(task) {
        // Show the details that vary across cards rather than repeating the scope.
        if (selectedEpic !== null) return '#' + task.id + ' · ' + (task.board || 'Default board');
        const parts = typeof scope === 'number' ? [] : [projectName(task.project_id)];
        if (task.epic_id != null) parts.push(epicName(task.epic_id));
        else if (typeof scope === 'number') parts.push('No epic');
        if (task.board && task.board !== 'tasks') parts.push(task.board);
        return parts.join(' / ');
    }

    // The list is searchable by ID and title. Render only the requested slice.
    function showChoices(limit = 50) {
        const results = el('scopeResults');
        const text = el('scopeSearch').value.trim().toLowerCase();
        results.replaceChildren();
        let matches = 0;
        function choice(title, meta, current, action) {
            if (!(title + ' ' + meta).toLowerCase().includes(text)) return;
            if (++matches > limit) return;
            const button = document.createElement('button');
            button.type = 'button';
            button.setAttribute('aria-pressed', String(current));
            button.textContent = title;
            const details = document.createElement('small');
            details.textContent = meta;
            button.append(details);
            button.onclick = () => {
                action();
                picker.close();
                showBoard();
            };
            results.append(button);
        }
        if (choosing === 'project') {
            const select = id => () => { scope = id; selectedEpic = null; };
            choice('Default board', 'Tasks on the original tasks board', scope === 'default', select('default'));
            choice('All boards', 'Include unassigned tasks', scope === 'all', select('all'));
            const counts = new Map();
            for (const e of epics.values()) counts.set(e.project_id, (counts.get(e.project_id) || 0) + 1);
            for (const p of projects.values()) {
                const count = counts.get(p.id) || 0;
                choice(p.name, '#' + p.id + ' · ' + count + (count === 1 ? ' epic' : ' epics'), scope === p.id, select(p.id));
            }
        } else {
            choice('All epics', 'Include tasks without an epic', selectedEpic === null, () => { selectedEpic = null; });
            for (const epic of epics.values()) {
                if (typeof scope === 'number' && epic.project_id !== scope) continue;
                const meta = ['#' + epic.id, epic.status, projectName(epic.project_id)];
                if (epic.blocked) meta.push(epic.blocked + ' blocked');
                choice(epic.title, meta.join(' · '), selectedEpic === epic.id, () => {
                    selectedEpic = epic.id;
                    scope = epic.project_id ?? 'all';
                });
            }
        }
        if (!matches) results.textContent = 'No matches. Try another name or ID.';
        if (matches > limit) {
            const more = document.createElement('button');
            more.textContent = 'Show more (' + (matches - limit) + ' remaining)';
            more.onclick = () => {
                showChoices(limit + 50);
                results.children[limit]?.focus();
            };
            results.append(more);
        }
    }

    function choose(kind) {
        choosing = kind;
        el('pickerHeading').textContent = kind === 'project' ? 'Projects' : 'Epics';
        el('scopeSearch').value = '';
        showChoices();
        picker.showModal();
        el('scopeResults').scrollTop = 0;
    }

    function projectOptions(select, selected, allowDefault = false) {
        const options = document.createDocumentFragment();
        if (allowDefault) options.append(new Option('Use board defaults', 'default'));
        options.append(new Option('Unassigned', ''));
        for (const p of projects.values()) options.append(new Option(projectName(p.id), p.id));
        select.replaceChildren(options);
        select.value = selected ?? '';
    }

    function edit(kind, id) {
        const project = kind === 'project';
        const item = (project ? projects : epics).get(id);
        editing = { kind, id, item };
        el('editorHeading').textContent = (item ? 'Edit ' : 'New ') + kind;
        el('scopeLabel').textContent = project ? 'Project name' : 'Epic title';
        el('scopeName').maxLength = project ? 200 : 512;
        el('scopeName').value = item?.name ?? item?.title ?? '';
        el('editorError').textContent = '';
        el('epicFields').hidden = project;
        if (!project) {
            projectOptions(el('parentProject'), item ? item.project_id : projects.get(scope)?.id);
            el('rollupHint').hidden = !item?.auto_status;
            el('moveHint').hidden = true;
            el('parentProject').onchange = event => {
                el('moveHint').hidden = !item || (Number(event.target.value) || null) === item.project_id;
            };
            const statuses = new Set(['Open', ...config.statuses]);
            if (item) statuses.add(item.status);
            el('epicStatus').replaceChildren(...Array.from(statuses, name => new Option(name, name)));
            el('epicStatus').value = item?.status ?? 'Open';
        }
        el('saveScope').textContent = item ? 'Save changes' : 'Create ' + kind;
        editor.showModal();
    }

    el('scopeForm').onsubmit = async event => {
        event.preventDefault();
        const { kind, id, item } = editing;
        const name = el('scopeName').value.trim();
        if (!name) {
            el('editorError').textContent = 'Enter a name or title.';
            return;
        }
        const data = kind === 'project' ? { name } : {
            title: name, project_id: Number(el('parentProject').value) || null, status: el('epicStatus').value
        };
        // In particular, setting status on a legacy epic opts out of automatic rollup.
        if (item) {
            for (const field of Object.keys(data)) {
                if (data[field] === item[field]) delete data[field];
            }
            if (!Object.keys(data).length) {
                editor.close();
                return;
            }
        }
        el('saveScope').disabled = true;
        try {
            const row = await request(kind + 's' + (id ? '/' + id : ''), id ? 'PATCH' : 'POST', data);
            selectedEpic = kind === 'epic' ? row.id : null;
            scope = kind === 'project' ? row.id : row.project_id ?? 'all';
            editor.close();
            await refresh();
        } catch (error) {
            el('editorError').textContent = error.message;
        } finally {
            el('saveScope').disabled = false;
        }
    };

    function epicOptions(selected) {
        const select = el('taskEpic');
        const project = el('taskProject').value;
        select.disabled = project === 'default';
        const options = document.createDocumentFragment();
        options.append(new Option(select.disabled ? 'Use board defaults' : 'No epic', ''));
        for (const epic of epics.values()) {
            if (String(epic.project_id ?? '') !== project) continue;
            options.append(new Option(epicName(epic.id) + ' · ' + epic.status, epic.id));
        }
        select.replaceChildren(options);
        select.value = selected ?? '';
    }

    function taskFields(task) {
        el('taskSaveError').textContent = '';
        projectOptions(el('taskProject'), task ? task.project_id : scope === 'all' ? null : scope, !task && scope === 'default');
        epicOptions(task ? task.epic_id : selectedEpic);
        originalAssignment = task && [el('taskProject').value, el('taskEpic').value];
    }

    function assignment() {
        if (el('taskProject').value === 'default') return {};
        const project = el('taskProject').value, epic = el('taskEpic').value;
        if (originalAssignment && originalAssignment[0] === project && originalAssignment[1] === epic) return {};
        return { project_id: Number(project) || null, epic_id: Number(epic) || null };
    }

    document.querySelectorAll('[data-dismiss]').forEach(button => {
        button.onclick = () => button.closest('dialog').close();
    });
    el('chooseProject').onclick = () => choose('project');
    el('chooseEpic').onclick = () => choose('epic');
    el('addProject').onclick = () => edit('project');
    el('addEpic').onclick = () => edit('epic');
    el('editProject').onclick = () => edit('project', scope);
    el('editEpic').onclick = () => edit('epic', selectedEpic);
    el('scopeSearch').oninput = () => showChoices();
    el('scopeRetry').onclick = refresh;
    el('taskProject').onchange = () => epicOptions();
    login.onclose = () => el('boardKey').value = '';
    el('boardCredentials').onsubmit = event => {
        event.preventDefault();
        key = el('boardKey').value.trim();
        el('boardKey').value = el('loginError').textContent = '';
        refresh();
    };

    return {
        refresh, loadError, summary, listTasks, cardLabel, taskFields, assignment,
        saveTask: (id, data) => request(id ? 'tasks/' + id : 'tasks', id ? 'PATCH' : 'POST', data),
        deleteTask: id => request('tasks/' + id, 'DELETE'),
        moveTask: (id, status) => request('tasks/' + id + '/move?status=' + encodeURIComponent(status) + '&agent=User', 'POST'),
        startWork: (id, agent) => request('tasks/' + id + '/start-work?agent=' + encodeURIComponent(agent), 'POST'),
        stopWork: id => request('tasks/' + id + '/stop-work', 'POST')
    };
})();
