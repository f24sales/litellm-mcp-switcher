import { Draft, preserveAlwaysOn } from './state.js';
const $ = id => document.getElementById(id);
const draft = new Draft();
let aliasRevisions = {};
const aliasRevision = () => "?revision=" + encodeURIComponent(aliasRevisions[$("admin-user").value] || "");
let token = '', identity, latest, projectId = '', timer, busy = false, refreshId = 0;
const deviceSlot = 'mcp-switcher.browser-login.v1';
let device = '';
try { device = localStorage.getItem(deviceSlot) || ''; } catch {}
const catalog = new Map();
const expanded = new Set();
const domainLoginMessage = 'Sign in to this domain to continue.';
let resumingAccess = false;
const clone = value => structuredClone(value);
function notify(text, error = false) { if (text === domainLoginMessage) return; $('message').textContent = text; $('message').classList.toggle('error', error); $('message').hidden = false; }
function hideMessage() { $('message').hidden = true; }
function node(tag, text, cls) { const el = document.createElement(tag); if (text) el.textContent = text; if (cls) el.className = cls; return el; }
async function api(path, options = {}) {
  if (identity?.orchestrator && path.startsWith('/api/') && path !== '/api/me' && !path.includes('key_name=')) {
    path += `${path.includes('?') ? '&' : '?'}key_name=${encodeURIComponent($('target-key').value)}`;
  }
  const response = await fetch(path, { ...options, headers: {...(token ? {'Authorization': `Bearer ${token}`} : {}), ...(device ? {'X-Switcher-Device': device} : {}), 'Content-Type': 'application/json', ...(options.headers || {})}, cache: 'no-store', redirect: 'manual' });
  if (response.type === 'opaqueredirect' || response.headers.get('cf-mitigated') === 'challenge') {
    hideMessage();
    $('access-notice').hidden = false;
    throw new Error(domainLoginMessage);
  }
  const data = await response.json().catch(() => null);
  if (response.ok && data === null) throw new Error('Switcher returned an unreadable response. Refresh to retry.');
  if (!response.ok) {
    if (response.status === 401) {
      if (!token && device) clearDevice();
      logout();
    }
    throw Object.assign(new Error(typeof data?.detail === 'string' ? data.detail : `Switcher request failed (HTTP ${response.status}).`), {status:response.status});
  }
  return data;
}
function base() { return identity.admin ? `/api/admin/users/${encodeURIComponent($('admin-user').value)}` : '/api'; }
function statePath() { return identity.admin ? base() : identity.orchestrator ? `/api/state?key_name=${encodeURIComponent($('target-key').value)}` : '/api/state'; }
function selectionChanged() {
  preserveAlwaysOn(draft.selection, latest?.always_on_mcps);
  if (identity.admin) {
    const selection = clone(draft.selection), revision = latest.revision;
    const path = base() + '/access';
    ++refreshId;
    draft.reset(latest, true);
    renderCards();
    return guarded(async () => {
      try {
        const state = await api(path, {method:'PUT', body:JSON.stringify({selection, revision})});
        latest = state; draft.reset(state, true); renderCards();
      } catch (error) {
        if (identity?.admin) await refresh(true);
        throw error;
      }
    });
  }
  draft.edit(draft.selection);
  updateActions(); renderCards();
}
const emailDialog = $('email-directory');
const emailTable = $('email-rows').closest('table');
let directoryVersion = 0;

function resetDirectory() {
  directoryVersion++;
  $('email-search').value = '';
  $('email-rows').replaceChildren();
  $('email-status').textContent = '';
  emailTable.hidden = true;
}

function filterDirectory() {
  const query = $('email-search').value.trim().toLowerCase();
  const rows = $('email-rows').rows;
  let count = 0;
  for (const row of rows) {
    row.hidden = !row.dataset.search.includes(query);
    if (!row.hidden) count++;
    else row.querySelector('[aria-pressed="true"]')?.click();
  }
  $('email-status').textContent = rows.length ? (count ? `${count} of ${rows.length} addresses` :
    'No matching addresses.') : 'No saved email addresses.';
  emailTable.hidden = count === 0;
}

function emailRow({email, alias, assigned}) {
  const row = node('tr');
  row.dataset.search = [email, alias].join(' ').toLowerCase();
  const address = node('th', email);
  address.scope = 'row';
  const actions = node('td');
  row.append(address, node('td', alias || (assigned ? 'Unmanaged bearer' : 'Unassigned')), actions);
  if (!alias) {
    actions.textContent = assigned ? 'Outside Switcher' : 'No bearer';
    return row;
  }

  const field = node('div', '', 'credential-field');
  const valueLabel = node('code', '••••••••••••');
  const show = node('button', 'Show'), copy = node('button', 'Copy');
  show.setAttribute('aria-pressed', 'false');
  field.append(valueLabel, show, copy);
  actions.append(field);

  for (const button of [show, copy]) {
    button.type = 'button';
    button.onclick = async () => {
      if (button === show && show.getAttribute('aria-pressed') === 'true') {
        valueLabel.textContent = '••••••••••••';
        show.textContent = 'Show';
        show.setAttribute('aria-pressed', 'false');
        return;
      }
      button.disabled = true;
      const active = () => emailDialog.open && row.isConnected && !row.hidden;
      try {
        const {value} = await api('/api/admin/users/' + encodeURIComponent(alias) + '/credentials/virtual',
          {method:'POST', body:JSON.stringify({email})});
        if (!active()) return;
        if (button === copy) {
          await navigator.clipboard.writeText(value);
          if (active()) $('email-status').textContent = 'Bearer copied for ' + email;
        } else {
          $('email-rows').querySelector('[aria-pressed="true"]')?.click();
          valueLabel.textContent = value;
          show.textContent = 'Hide';
          show.setAttribute('aria-pressed', 'true');
        }
      } catch (error) {
        if (active()) $('email-status').textContent = error.message;
      } finally {
        button.disabled = false;
      }
    };
  }
  return row;
}

$('email-search').oninput = filterDirectory;
emailDialog.onclose = resetDirectory;
$('open-emails').onclick = async () => {
  resetDirectory();
  const version = directoryVersion;
  $('email-status').textContent = 'Loading addresses…';
  $('email-search').disabled = true;
  emailDialog.showModal();
  try {
    const {entries} = await api('/api/admin/citadel/emails');
    if (!emailDialog.open || directoryVersion !== version) return;
    $('email-rows').replaceChildren(...entries.map(emailRow));
    $('email-search').disabled = false;
    filterDirectory();
    $('email-search').focus();
  } catch (error) {
    if (emailDialog.open && directoryVersion === version) $('email-status').textContent = error.message;
  }
};

let citadelTarget = '', citadelInitial = null;
function citadelEmails() {
  return [...new Set($('citadel-emails').value.split(/[\n,]/).map(s => s.trim().toLowerCase()).filter(Boolean))].sort();
}
function citadelDirty() {
  return citadelInitial && (JSON.stringify(citadelEmails()) !== JSON.stringify(citadelInitial.emails)
    || $('citadel-direct').checked !== citadelInitial.direct
    || $('citadel-login-direct').checked !== citadelInitial.login_direct);
}
function showCurlCommands(grant) {
  const panel = $('citadel-curl');
  if (!panel) return;
  const virtual = grant?.direct && $('citadel-direct').checked;
  const login = grant?.login_direct && $('citadel-login-direct').checked;
  $('curl-virtual').hidden = !virtual;
  $('curl-switcher').hidden = !login;
  panel.hidden = !virtual && !login;
  if (panel.hidden) panel.open = false;
}
document.querySelectorAll('[data-copy-curl]').forEach(button => {
  button.onclick = () => guarded(async () => {
    const path = base() + '/citadel/curl/' + button.dataset.copyCurl;
    if (!navigator.clipboard) throw new Error('Clipboard access requires a secure browser connection.');
    const result = api(path, {method:'POST'});
    if (typeof ClipboardItem === 'function' && navigator.clipboard.write) {
      const content = result.then(({command}) => new Blob([command], {type:'text/plain'}));
      await Promise.all([result, navigator.clipboard.write([new ClipboardItem({'text/plain': content})])]);
    } else {
      await navigator.clipboard.writeText((await result).command);
    }
    notify('Command copied with the selected bearer.');
  });
});
function showCitadel(target, grant) {
  $('citadel-access').hidden = !grant;
  const hasLogin = Boolean(grant && latest?.has_switcher_login);
  $('citadel-login-option').hidden = !hasLogin;
  $('citadel-login-direct').disabled = !hasLogin;
  if (!hasLogin) $('citadel-login-direct').checked = false;
  if (!grant) { showCurlCommands(null); citadelTarget = ''; citadelInitial = null; $('citadel-emails').value = ''; return; }
  if (citadelTarget !== target || !citadelDirty()) {
    if (citadelTarget !== target || citadelInitial?.revision !== grant.revision) {
      $('citadel-emails').value = grant.emails.join('\n');
      $('citadel-direct').checked = grant.direct;
      $('citadel-login-direct').checked = hasLogin && grant.login_direct;
    }
    citadelTarget = target;
    citadelInitial = grant;
  }
  showCurlCommands(grant);
  $('save-citadel').disabled = busy || !citadelDirty();
}
$('citadel-access').addEventListener('input', () => {
  showCurlCommands(latest?.citadel);
  $('save-citadel').disabled = busy || !citadelDirty();
});
$('save-citadel').onclick = () => guarded(async () => {
  const grant = await api(base() + '/citadel', {method:'PUT', body:JSON.stringify({
    emails:citadelEmails(), direct:$('citadel-direct').checked,
    login_direct:$('citadel-login-direct').checked, revision:citadelInitial.revision})});
  latest.citadel = grant;
  citadelTarget = '';
  showCitadel(latest.target_key, grant);
  notify('Citadel access saved for the next manual scan.');
});
function clearCredentials() {
  showCitadel('', null);
  for (const kind of ['virtual', 'switcher']) {
    $(kind + '-value').value = '';
    const eye = $(kind + '-eye');
    eye.setAttribute('aria-pressed', 'false');
    eye.title = eye.getAttribute('aria-label').replace(/^Hide /, 'Show ');
    eye.setAttribute('aria-label', eye.title);
  }
}
function updateActions() {
  for (const id of ['select-all', 'clear-all', 'new-project', 'project'])
    $(id).disabled = busy || !latest;
  $('target-key').disabled = $('admin-user').disabled = busy;
  const selected = Boolean(identity?.admin && $('admin-user').value);
  const loaded = selected && latest?.target_key === $('admin-user').value;
  if (loaded && latest.citadel !== undefined) showCitadel(latest.target_key, latest.citadel);
  $('citadel-access').disabled = busy || !loaded;
  $('open-emails').disabled = $('create-alias').disabled = busy || !identity?.admin;
  $('rename-alias').disabled = $('delete-alias').disabled = busy || !selected;
  for (const [kind, issued, action] of [
    ['virtual', true, 'rotate'], ['switcher', latest?.has_switcher_login, 'issue-login']
  ]) {
    $(kind + '-eye').disabled = $(kind + '-copy').disabled = busy || !loaded || !issued;
    $(kind + '-value').placeholder = loaded ? (issued ? '••••••••••••' : 'Not created') : 'Select an alias';
    $(action).disabled = busy || !loaded;
    $(action).textContent = kind === 'virtual' ? 'Rotate bearer' : (issued ? 'Rotate login' : 'Create login');
  }
  const known = loaded && typeof latest.bearer_enabled === 'boolean';
  $('bearer-enabled').disabled = busy || !known;
  $('bearer-enabled').checked = known && latest.bearer_enabled;
  $('bearer-status').textContent = !known ? 'Status unavailable' : latest.bearer_enabled ? 'Enabled' : 'Disabled';
  if (known && !latest.bearer_enabled) $('rotate').disabled = true;
  const canDeleteLogin = loaded && latest.has_switcher_login;
  $('delete-login').hidden = !canDeleteLogin;
  $('delete-login').disabled = busy || !canDeleteLogin;
  $('remember-device').disabled = busy || !window.isSecureContext;
  $('logout').disabled = busy;
  $('refresh-now').disabled = busy;
  $('refresh-catalog').hidden = !identity?.admin;
  $('refresh-catalog').disabled = busy || latest?.catalog_refreshing;
  $('refresh-catalog').textContent = latest?.catalog_refreshing ? 'Refreshing tool catalog…' : 'Refresh tool catalog';
  $('save-config').hidden = !identity?.admin;
  $('save-config').disabled = busy || latest?.config_changed !== true || draft.dirty || draft.conflict ||
    ['pending', 'uncertain'].includes(latest?.operation.status);
  $('save-config').title = latest?.config_changed === false ? 'Already saved in permissions.json' :
    latest && latest.config_changed == null ? 'Cannot compare with permissions.json' : '';
  for (const control of document.querySelectorAll('#servers .active-switch'))
    control.disabled = control.dataset.locked === 'true' || busy || !latest || draft.dirty || draft.conflict;
  $('conflict').hidden = !draft.conflict;
  $('draft-state').textContent = draft.dirty ? 'Unsaved selection' : 'In sync';
  $('selection-count').textContent = `${Object.keys(draft.selection.servers).length} selected`;
  const pending = latest && ['pending', 'uncertain'].includes(latest.operation.status);
  $('apply').disabled = busy || !latest || !draft.dirty || draft.conflict || pending;
  $('discard').disabled = busy || (!draft.dirty && !draft.conflict);
  $('save-project').disabled = busy || !latest;
  $('delete-project').disabled = busy || !projectId;
  $('rename-project').disabled = busy || !projectId;
}
function rebuildProjects() {
  const select = $('project'); select.replaceChildren(new Option('Current LiteLLM selection', ''));
  for (const p of latest.projects) select.add(new Option(p.name, p.id));
  if (!latest.projects.some(p => p.id === projectId)) projectId = '';
  select.value = projectId;
}
async function refresh(force = false) {
  if (!identity || (identity.admin && !$('admin-user').value)) return;
  const epoch = draft.epoch, id = ++refreshId, path = statePath();
  try {
    const state = await api(path);
    if (id !== refreshId || path !== statePath()) return;
    for (const server of state.servers) {
      const sid = server.server_id, cached = catalog.get(sid);
      if (cached && (cached.revision !== server.tool_revision ||
          JSON.stringify(latest?.ceiling.servers[sid]) !== JSON.stringify(state.ceiling.servers[sid]))) catalog.delete(sid);
    }
    latest = state;
    if (identity.orchestrator) $('apply-note').textContent = `Applies to every client using LiteLLM key ${state.target_key}.`;
    if (force) draft.reset(state, identity.admin); else draft.accept(state, epoch, identity.admin);
    preserveAlwaysOn(draft.selection, state.always_on_mcps);
    rebuildProjects(); renderCards(); updateActions();
    $('sync-state').textContent = state.citadel_error || state.catalog_error || `Synced ${new Date().toLocaleTimeString()}`;
    $('operation').hidden = !['pending', 'uncertain', 'conflict'].includes(state.operation.status);
    $('operation').textContent = state.operation.message || '';
    if (state.catalog_refreshing) pollCatalog();
  } catch (e) {
    if (id !== refreshId || !identity || path !== statePath()) return;
    $('sync-state').textContent = e.message === domainLoginMessage ? 'Waiting for domain sign-in' : 'Refresh failed · your selection is preserved';
    notify(e.message, true);
  }
}
function renderCards() {
  if (!latest) return;
  const cards = document.createDocumentFragment();
  const search = $('search').value.toLowerCase();
  $('empty').hidden = latest.servers.length > 0;
  for (const server of latest.servers) {
    const sid = server.server_id;
    const pinned = latest.always_on_mcps?.includes(sid);
    if (!`${server.alias} ${server.server_name}`.toLowerCase().includes(search)) continue;
    const selected = Object.hasOwn(draft.selection.servers, sid);
    const allowed = Object.hasOwn(latest.ceiling.servers, sid);
    const card = node('article', '', `server${selected ? ' selected' : ''}`);
    const head = node('div', '', 'server-head');
    const check = node('input', '', 'server-check'); check.type = 'checkbox'; check.checked = selected;
    check.checked = identity.orchestrator ? allowed : selected;
    check.disabled = pinned || identity.orchestrator;
    check.setAttribute('aria-label', `${identity.admin || identity.orchestrator ? 'Allowed' : 'Selected'}: ${server.alias || server.server_name}`);
    check.onchange = () => {
      if (check.checked) draft.selection.servers[sid] = null; else delete draft.selection.servers[sid];
      selectionChanged();
    };
    const heading = node('div', '', 'server-heading');
    const title = node('h2', server.server_name || server.alias, 'server-title');
    if (server.icon) {
      const icon = node('img'); icon.alt = ''; icon.width = icon.height = 16;
      icon.onerror = () => icon.remove(); icon.src = server.icon; title.prepend(icon);
    }
    if (identity.admin || identity.orchestrator) {
      const toggle = node('input', '', 'active-switch');
      toggle.type = 'checkbox'; toggle.setAttribute('role', 'switch');
      toggle.setAttribute('aria-label', `Active: ${server.alias || server.server_name}`);
      toggle.checked = Object.hasOwn(latest.active.servers, sid);
      toggle.dataset.locked = String(Boolean(pinned || (!identity.admin && !allowed) ||
        ['pending', 'uncertain'].includes(latest.operation.status)));
      toggle.disabled = busy || draft.dirty || draft.conflict || toggle.dataset.locked === 'true';
      toggle.onchange = () => {
        const enabled = toggle.checked, target = latest.target_key, revision = latest.revision;
        toggle.checked = !enabled;
        guarded(async () => {
          try {
            await api(`/api/targets/${encodeURIComponent(target)}/servers/${encodeURIComponent(sid)}/active`,
              {method:'PUT', body:JSON.stringify({enabled, revision})});
          } finally { await refresh(true); }
        });
      };
      title.append(toggle);
    }
    heading.append(title, node('div', server.alias, 'alias'));
    const summary = node('summary', 'Tools');
    const badge = node('span');
    function updateStatus() {
      const entry = catalog.get(sid);
      const status = entry?.status || server.tool_status || 'pending';
      badge.textContent = status === 'pending' ? 'Not checked yet' : status;
      badge.className = `status ${status}`;
      if (entry?.status === 'reachable') {
        const count = selectedToolCount(entry.tools, draft.selection.servers[sid]);
        summary.textContent = `Tools · ${count} of ${entry.tools.length} ${identity.admin ? 'permitted' : 'selected'}`;
      } else {
        summary.textContent = 'Tools';
      }
    }
    updateStatus();
    head.append(check, heading, badge);
    card.append(head);
    const details = node('details'); details.open = expanded.has(sid);
    const body = node('div', '', 'tools');
    details.append(summary, body);
    if (details.open) renderTools(sid, body);
    details.ontoggle = async () => {
      if (!details.isConnected) return;
      if (!details.open) { expanded.delete(sid); return; }
      expanded.add(sid);
      if (!catalog.has(sid)) {
        body.replaceChildren(node('p', 'Discovering tools…'));
        const target = latest.target_key, permission = JSON.stringify(latest.ceiling.servers[sid]);
        try { const result = await api(`${base()}/servers/${encodeURIComponent(sid)}/tools`);
          if (latest?.target_key !== target || JSON.stringify(latest.ceiling.servers[sid]) !== permission) return;
          catalog.set(sid, result); }
        catch (e) { if (latest?.target_key !== target) return; catalog.set(sid, {status:'error', tools:[], message:e.message}); }
        if (!details.isConnected) return;
        updateStatus();
      }
      if (details.open) renderTools(sid, body);
    };
    if (allowed || identity.admin) {
      const section = node('div', '', 'tool-disclosure');
      const reload = node('button', '↻', 'tool-refresh');
      reload.type = 'button'; reload.title = 'Refresh tools for ' + (server.alias || server.server_name);
      reload.setAttribute('aria-label', reload.title);
      reload.onclick = () => guarded(async () => {
        const target = latest.target_key;
        const result = await api(`${base()}/servers/${encodeURIComponent(sid)}/tools?refresh=true`);
        if (latest?.target_key !== target) return;
        catalog.set(sid, result);
        if (details.isConnected) {
          details.open = true;
          updateStatus();
          renderTools(sid, body);
        }
        if (result.status === 'error') notify(result.message, true);
      });
      section.append(details, reload); card.append(section);
    }
    cards.append(card);
  }
  $('servers').replaceChildren(cards);
}
function selectedToolCount(tools, selectedNames) {
  if (selectedNames === null) return tools.length;
  return tools.filter(tool => selectedNames?.includes(tool.name)).length;
}
function renderTools(sid, body) {
  const entry = catalog.get(sid); body.replaceChildren();
  if (!entry) { body.append(node('p', 'Discovering tools…')); return; }
  if (entry.status !== 'reachable') {
    body.append(node('p', entry.message || 'Tool discovery failed. Saved access is preserved.'));
    return;
  }
  const selected = Object.hasOwn(draft.selection.servers, sid);
  const pinned = latest.always_on_mcps?.includes(sid);
  const chosen = draft.selection.servers[sid];
  const actions = node('div', '', 'tool-actions');
  const label = node('label', '', 'tool-row tool-select-all');
  const all = node('input');
  all.type = 'checkbox';
  const checkedCount = selectedToolCount(entry.tools, chosen);
  all.checked = selected && (chosen === null || (checkedCount > 0 && checkedCount === entry.tools.length));
  all.indeterminate = checkedCount > 0 && checkedCount < entry.tools.length;
  all.disabled = pinned;
  all.onchange = () => {
    if (all.checked) draft.selection.servers[sid] = null;
    else delete draft.selection.servers[sid];
    selectionChanged();
  };
  label.append(all, node('span', 'All tools'));
  actions.append(label); body.append(actions);
  const list = node('div', '', 'tool-list');
  for (const tool of entry.tools) {
    const row = node('label', '', 'tool-row'), check = node('input'); check.type = 'checkbox';
    check.checked = selected && (chosen === null || chosen.includes(tool.name));
    check.disabled = pinned;
    check.onchange = () => {
      const names = new Set(selected ? (chosen === null ? entry.tools.map(t => t.name) : chosen) : []);
      if (check.checked) names.add(tool.name); else names.delete(tool.name);
      if (names.size) draft.selection.servers[sid] = [...names].sort(); else delete draft.selection.servers[sid];
      selectionChanged();
    };
    const text = node('span', tool.name); text.append(node('small', tool.description)); row.append(check, text); list.append(row);
  }
  body.append(list);
  if (!entry.tools.length) body.append(node('p', 'Discovery succeeded; this server returned no tools.'));
}
async function guarded(fn) { if (busy) return; busy = true; $('servers').inert = true; updateActions(); hideMessage(); try { await fn(); } catch (e) { notify(e.message, true); } finally { busy = false; $('servers').inert = false; updateActions(); } }
function askName(title, value = '', alias = false) {
  document.querySelector('label[for="project-name"]').textContent = alias ? 'Alias name' : 'Project name';
  $('dialog-submit').textContent = alias ? title : 'Save project';
  $('project-name').maxLength = alias ? 64 : 100;
  return new Promise(resolve => { const dialog = $('name-dialog'); $('dialog-title').textContent = title; $('project-name').value = value;
    dialog.returnValue = ''; dialog.addEventListener('close', () => resolve(dialog.returnValue === 'save' ? $('project-name').value.trim() : null), {once:true}); dialog.showModal(); });
}
async function saveProject(rename = false, create = false) {
  const project = latest.projects.find(p => p.id === projectId);
  let name = project && !create ? project.name : null;
  if (rename || !name) name = await askName(rename ? 'Rename project' : 'Name your project', name || '');
  if (!name) return;
  const current = create ? null : project;
  const result = await api(current ? `/api/projects/${current.id}` : '/api/projects', {
    method: current ? 'PUT' : 'POST', body: JSON.stringify({name, selection: clone(draft.selection), version: current?.version || null})});
  projectId = result.id;
  await refresh(); notify('Project saved. Use Apply to activate this selection.');
}
function setTimer() { clearInterval(timer); const seconds = Number($('refresh').value); if (seconds) timer = setInterval(() => { if (!busy && !document.hidden && $('access-notice').hidden) refresh(); }, seconds * 1000); }
function clearDevice() {
  try { if (localStorage.getItem(deviceSlot) === device) localStorage.removeItem(deviceSlot); } catch {}
  device = '';
}
function logout() { emailDialog.close(); $('access-notice').hidden = true; clearCredentials(); clearInterval(timer); token = ''; identity = null; latest = null; refreshId++; catalog.clear(); expanded.clear(); projectId = ''; draft.dirty = false; draft.epoch++; $('workspace').hidden = true; $('identity').hidden = true; $('login').hidden = false; $('bearer').value = ''; }
$('login-form').onsubmit = event => {
  event.preventDefault(); token = $('bearer').value.trim(); $('bearer').value = '';
  openWorkspace();
};
async function openWorkspace() {
  try {
    identity = await api('/api/me'); $('remember-device').checked = identity.remembered; $('access-notice').hidden = true; hideMessage(); $('who').textContent = identity.name; $('identity').hidden = false;
    $('login').hidden = true; $('workspace').hidden = false;
    $('target-bar').hidden = !identity.orchestrator;
    if (identity.orchestrator) $('target-key').replaceChildren(...identity.key_names.map(name => new Option(name, name)));
    $('admin-bar').hidden = !identity.admin; $('project-bar').hidden = identity.admin;
    $('workspace-label').textContent = identity.admin ? 'ADMINISTRATION' : identity.orchestrator ? 'ORCHESTRATOR' : 'YOUR WORKSPACE';
    $('mode-description').textContent = identity.admin ? 'Define the MCP servers and tools each user may choose from.' : 'Choose your tools. Save a project. Apply when you\'re ready.';
    $('apply').hidden = $('discard').hidden = identity.admin;
    $('apply-note').textContent = identity.admin ? 'Changes apply immediately. Save config keeps server grants across restarts.' : 'Applies to every client using your assigned LiteLLM key.';
    if (identity.admin) { const data = await api('/api/admin/users'); aliasRevisions = data.revisions; $('admin-user').replaceChildren(...data.users.map(name => new Option(name, name))); }
    const value = String(identity.refresh_seconds); if (![...$('refresh').options].some(o => o.value === value)) $('refresh').add(new Option(`${value} seconds`, value));
    $('refresh').value = value; updateActions(); await refresh(true); setTimer();
  } catch (e) {
    if (e.message === domainLoginMessage) {
      identity = null; $('workspace').hidden = $('identity').hidden = true; $('login').hidden = false;
    } else { logout(); notify(e.message, true); }
  }
}
async function resumeAccess() {
  if ($('access-notice').hidden || (!token && !device) || resumingAccess || busy) return;
  resumingAccess = true;
  try {
    if (!identity) { await openWorkspace(); return; }
    await api('/api/me');
    $('access-notice').hidden = true;
    hideMessage();
    await refresh();
  } catch (e) { notify(e.message, true); }
  finally { resumingAccess = false; }
}
$('resume-access').onclick = resumeAccess;
window.addEventListener('focus', resumeAccess);
$('remember-device').onchange = () => guarded(async () => {
  const box = $('remember-device');
  const remember = box.checked;
  try {
    localStorage.setItem(deviceSlot, device);
    const result = await api('/api/browser-login?remember=' + remember, {method:'PUT'});
    localStorage.setItem(deviceSlot, result.device);
    device = result.device;
    const previousToken = token;
    token = '';
    try {
      const me = await api('/api/me');
      if (me.remembered !== remember) throw new Error('Browser login could not be verified.');
    } catch (error) {
      token = previousToken;
      clearDevice();
      if (token) await openWorkspace();
      throw new Error('Could not save this browser login. Check HTTPS and cookie settings.');
    }
    notify(remember ? 'Login saved for this browser for 90 days.' : 'Login will end when this browser session closes.');
  } catch (error) {
    box.checked = !remember;
    throw error;
  }
});
$('logout').onclick = () => guarded(async () => {
  if (device) {
    await api('/api/browser-login', {method:'DELETE'});
    clearDevice();
  }
  logout();
});
$('target-key').onchange = () => {
  if (busy || (draft.dirty && !confirm('Discard this key’s unsaved selection and change target?'))) {
    $('target-key').value = latest?.target_key || identity.key_names[0]; return;
  }
  catalog.clear(); expanded.clear(); projectId = ''; latest = null;
  refreshId++; draft.dirty = false; draft.epoch++; $('servers').replaceChildren(); updateActions(); refresh(true);
};
$('admin-user').onchange = () => { clearCredentials(); catalog.clear(); expanded.clear(); latest = null; draft.dirty = false; draft.epoch++; $('servers').replaceChildren(); updateActions(); refresh(true); };
$('search').oninput = renderCards;
$('refresh').onchange = setTimer;
$('refresh-now').onclick = () => refresh();
$('refresh-catalog').onclick = () => guarded(async () => {
  await api('/api/admin/tool-catalog/refresh', {method:'POST'});
  await refresh();
});
let catalogTimer;
function pollCatalog() {
  clearTimeout(catalogTimer);
  catalogTimer = setTimeout(async () => {
    if (identity && latest?.catalog_refreshing && $('access-notice').hidden) await refresh();
  }, 2500);
}
$('select-all').onclick = () => { for (const server of latest.servers) if (identity.admin || Object.hasOwn(latest.ceiling.servers, server.server_id)) draft.selection.servers[server.server_id] = null; selectionChanged(); };
$('clear-all').onclick = () => { draft.selection.servers = {}; selectionChanged(); };
$('discard').onclick = () => { projectId = ''; refresh(true); };
$('project').onchange = () => {
  projectId = $('project').value;
  const project = latest.projects.find(p => p.id === projectId);
  if (project) draft.edit(project.selection); else draft.reset(latest, identity.admin);
  preserveAlwaysOn(draft.selection, latest.always_on_mcps);
  renderCards(); updateActions();
};
$('new-project').onclick = () => guarded(() => saveProject(false, true));
$('save-project').onclick = () => guarded(() => saveProject());
$('rename-project').onclick = () => guarded(() => saveProject(true));
$('delete-project').onclick = () => guarded(async () => {
  const project = latest.projects.find(p => p.id === projectId);
  if (project && confirm(`Delete project “${project.name}”? Active permissions will stay as they are.`)) {
    await api(`/api/projects/${project.id}?version=${project.version}`, {method:'DELETE'}); projectId = ''; await refresh(); notify('Project deleted.');
  }
});
$('apply').onclick = () => guarded(async () => {
  const data = await api('/api/apply', {method:'POST', body:JSON.stringify({selection:draft.selection, revision:draft.revision})});
  latest = data; draft.reset(data, identity.admin); renderCards(); updateActions(); notify('Access verified in LiteLLM.');
  if (identity.orchestrator) await refresh(true);
});
window.addEventListener('beforeunload', event => { if (draft.dirty) { event.preventDefault(); event.returnValue = ''; } });
async function selectAdminAlias(name) {
  const {users, revisions} = await api('/api/admin/users');
  aliasRevisions = revisions;
  const select = $('admin-user');
  select.replaceChildren(...users.map(user => new Option(user, user)));
  if (users.includes(name)) select.value = name;
  clearCredentials(); catalog.clear(); expanded.clear(); latest = null; refreshId++;
  draft.reset({ceiling:{servers:{}}, revision:null}, true);
  $('servers').replaceChildren(); updateActions();
  if (select.value) await refresh(true);
}
$('create-alias').onclick = () => guarded(async () => {
  const name = await askName('New alias', '', true);
  if (!name) return;
  await api('/api/admin/users', {method:'POST', body:JSON.stringify({name})});
  await selectAdminAlias(name); notify('Alias and LiteLLM virtual bearer created.');
});
$('rename-alias').onclick = () => guarded(async () => {
  const old = $('admin-user').value;
  const name = await askName('Rename alias', old, true);
  if (!name || name === old) return;
  await api(base() + '/name' + aliasRevision(), {method:'PUT', body:JSON.stringify({name})});
  await selectAdminAlias(name); notify('Alias renamed.');
});
$('delete-alias').onclick = () => guarded(async () => {
  const name = $('admin-user').value;
  if (!confirm(`Delete ${name}, revoke its virtual key and Switcher login, and remove its saved projects?`)) return;
  await api(base() + aliasRevision(), {method:'DELETE'});
  await selectAdminAlias(); notify('Alias deleted.');
});
$('issue-login').onclick = () => guarded(async () => {
  const name = $('admin-user').value;
  if (latest.has_switcher_login && !confirm(`Rotate the Switcher login for ${name}? The current login will stop working.`)) return;
  clearCredentials();
  await api(base() + '/login' + aliasRevision(), {method:'POST'});
  await selectAdminAlias(name); notify('Switcher login issued.');
});
$('delete-login').onclick = () => guarded(async () => {
  const name = $('admin-user').value;
  const citadelNote = latest.citadel?.login_direct ? ' Run the Citadel scan to revoke its header access.' : '';
  if (!confirm(`Delete the Switcher login for ${name}? Its WebUI login will stop working immediately.${citadelNote}`)) return;
  clearCredentials();
  await api(base() + '/login' + aliasRevision(), {method:'DELETE'});
  await selectAdminAlias(name); notify('Switcher login deleted.');
});
for (const kind of ['virtual', 'switcher']) {
  const eye = $(kind + '-eye'), field = $(kind + '-value');
  eye.onclick = () => guarded(async () => {
    if (field.value) { clearCredentials(); return; }
    const {value} = await api(base() + '/credentials/' + kind, {method:'POST'});
    field.value = value;
    eye.title = eye.getAttribute('aria-label').replace(/^Show /, 'Hide ');
    eye.setAttribute('aria-label', eye.title);
    eye.setAttribute('aria-pressed', 'true');
  });
  $(kind + '-copy').onclick = () => guarded(async () => {
    const {value} = await api(base() + '/credentials/' + kind, {method:'POST'});
    await navigator.clipboard.writeText(value);
    notify('Bearer copied.');
  });
}
window.addEventListener('pagehide', () => { emailDialog.close(); clearCredentials(); });
$('bearer-enabled').onchange = () => {
  const enabled = $('bearer-enabled').checked, name = $('admin-user').value;
  $('bearer-enabled').checked = latest.bearer_enabled;
  if (!enabled && !confirm(`Disable the LiteLLM virtual bearer for ${name}? All clients using it will lose access.`)) return;
  guarded(async () => {
    ++refreshId;
    try {
      const result = await api(base() + '/enabled', {method:'PUT',
        body:JSON.stringify({enabled, revision:aliasRevisions[name]})});
      latest.bearer_enabled = result.bearer_enabled;
      notify(`Virtual bearer ${enabled ? 'enabled' : 'disabled'} for ${name}.`);
    } catch (error) {
      if (identity?.admin) await refresh(true);
      throw error;
    }
  });
};
$('rotate').onclick = () => guarded(async () => {
  const name = latest.target_key, path = base() + '/rotation';
  if (!confirm(`Do you really want to rotate the virtual bearer for ${name}?\n\nOnce the replacement is verified, the old bearer will stop working. Update external clients afterwards and run the Citadel scan to apply managed access changes.`)) return;
  clearCredentials();
  const storageKey = 'switcher.rotation.' + name;
  let request = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
  if (!request) {
    const preview = await api(path + '/preview', {method:'POST'});
    request = {revision:preview.revision, operation_id:preview.operation_id};
    sessionStorage.setItem(storageKey, JSON.stringify(request));
  }
  try {
    const result = await api(path, {method:'POST', body:JSON.stringify(request)});
    if (['verified', 'conflict'].includes(result.status)) sessionStorage.removeItem(storageKey);
    await selectAdminAlias(name);
    notify(result.message, result.status !== 'verified');
  } catch (error) {
    if (error.status === 409 && /fresh rotation preview/.test(error.message)) sessionStorage.removeItem(storageKey);
    throw error;
  }
});
$('save-config').onclick = () => guarded(async () => {
  const {target_key, revision} = latest;
  await api(`${base()}/permissions`, {method:'PUT', body:JSON.stringify({revision})});
  if (latest?.target_key !== target_key) return;
  refreshId++;
  if (latest.revision === revision) latest.config_changed = false;
  notify(`Saved permissions for ${target_key}.`);
});

if (device) openWorkspace();
