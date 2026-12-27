'use strict';

const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="scheduler-token"]').content;
const form = $('task-form');
const fields = form.elements;
const labels = {
  scheduled: '已安排', paused: '已暂停', queued: '排队中', waiting: '等待额度', running: '执行中',
  completed: '已完成', failed: '执行失败', review: '需检查会话', submitted: '已提交',
  saved: '保存', imported: '导入', enabled: '启用', deleted: '删除', thread_created: '创建会话',
  desktop_queued: '已进入桌面队列', desktop_running: '桌面端执行中',
  interrupted: '已执行 · 中断', not_submitted: '未提交', reconciled: '已核对轮次',
};
const modes = {reset: '额度重置', once: '单次', daily: '每日'};
const busy = new Set(['queued', 'waiting', 'running']);
const openLogProjects = new Set();
const openLogConversations = new Set();
const taskProjectStorage = 'scheduler-open-task-projects';
const selectedConversationStorage = 'scheduler-selected-conversation';
const platformFilterStorage = 'scheduler-platform-filter';
const openTaskProjects = readStoredSet(taskProjectStorage);
let selectedConversationKey = readStoredValue(selectedConversationStorage);
let selectedPlatformFilter = readStoredValue(platformFilterStorage) || 'all';
let taskTreeInitialized = false;
let tasks = [];
let projects = [];
let models = [];
let platforms = [
  {id: 'codex', name: 'Codex', implemented: true, supports_reset_schedule: true,
   description: 'Codex 桌面端项目会话', menu: [
     {id: 'tasks', label: '任务调度', description: '把定时提示词交给 Codex 桌面会话，或在额度恢复后自动新建项目会话。'},
     {id: 'projects', label: '项目管理', description: '从 Codex 导入项目目录，创建任务时可直接选择。'},
     {id: 'logs', label: '执行记录', description: '查看调度状态与 Codex 执行结果。'},
   ]},
  {id: 'workbuddy', name: 'WorkBuddy', implemented: false, supports_reset_schedule: false,
   description: 'WorkBuddy 平台适配器（待实现）', menu: [
     {id: 'tasks', label: 'WorkBuddy 任务', description: 'WorkBuddy 平台适配器尚未实现，可先保存占位任务。'},
     {id: 'logs', label: 'WorkBuddy 记录', description: '查看 WorkBuddy 执行记录。'},
   ]},
  {id: 'dsh', name: 'DSH', implemented: false, supports_reset_schedule: false,
   description: 'DSH 平台适配器（待实现）', menu: [
     {id: 'tasks', label: 'DSH 任务', description: 'DSH 平台适配器尚未实现，可先保存占位任务。'},
     {id: 'logs', label: 'DSH 记录', description: '查看 DSH 执行记录。'},
   ]},
];
let editing = null;
let currentView = 'tasks';
let lastEvents = [];
let requestSequence = 0;
let renderedSequence = 0;
let snapshot = '';
let projectGeneration = 0;

function readStoredSet(key) {
  try {
    const value = JSON.parse(localStorage.getItem(key) || '[]');
    return new Set(Array.isArray(value) ? value : []);
  } catch {
    return new Set();
  }
}

function storeStoredSet(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify([...value]));
  } catch {}
}

function readStoredValue(key) {
  try {
    return localStorage.getItem(key) || '';
  } catch {
    return '';
  }
}

function storeStoredValue(key, value) {
  try {
    if (value) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
  } catch {}
}

async function api(path, method = 'GET', data, timeout = 65000) {
  const headers = {};
  if (method !== 'GET') headers['X-Scheduler-Token'] = token;
  if (data !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(`/api/${path}`, {
    method, headers, body: data === undefined ? undefined : JSON.stringify(data),
    signal: AbortSignal.timeout(timeout),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `连接失败（${response.status}）`);
  return result;
}

function node(tag, value, className) {
  const element = document.createElement(tag);
  if (value) element.textContent = value;
  if (className) element.className = className;
  return element;
}

function action(label, handler) {
  const button = node('button', label);
  button.type = 'button';
  button.addEventListener('click', handler);
  return button;
}

function showText(id, value, hideEmpty = false) {
  const element = $(id);
  element.textContent = value;
  if (hideEmpty) element.hidden = !value;
}

function timestamp(value, seconds = false) {
  if (!value) return '';
  const date = new Date(value * 1000);
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
    ...(seconds ? {second: '2-digit'} : {}), hourCycle: 'h23',
  }).format(date);
}

function localInput(date) {
  const adjusted = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return adjusted.toISOString().slice(0, 16);
}

function taskStatus(task) {
  if (task.phase === 'running' && task.turn_id) return 'desktop_running';
  if (task.phase !== 'idle') return task.phase;
  if (task.enabled && ['failed', 'desktop_queued', 'interrupted', 'not_submitted'].includes(task.result)) return task.result;
  if (task.enabled) return 'scheduled';
  return task.result || 'paused';
}

function isScheduledPendingTask(task) {
  return task.enabled && ['idle', 'queued', 'waiting'].includes(task.phase);
}

function taskRow(task) {
  const row = node('tr');
  const name = node('td');
  const platformId = task.platform || 'codex';
  const platform = platformFor(platformId);
  const isCodexTask = platformId === 'codex';
  const sessionText = isCodexTask
    ? (task.create_new ? `${task.project} · 新建会话「${task.session_name || task.name}」` : task.project)
    : `${platform.name}${platform.implemented ? '' : ' · 平台适配器待实现'}`;
  name.append(node('strong', task.name), node('span', sessionText, 'meta'));
  const due = node('td', timestamp(task.pending_at || task.next_at) || '—');
  due.append(node('span', modes[task.mode], 'meta'));
  let modelText;
  if (isCodexTask) {
    const selectedModel = task.model ? (models.find(item => item.id === task.model)?.name || task.model) :
      (task.create_new ? '默认模型' : '沿用会话模型');
    modelText = `Codex · ${selectedModel}`;
  } else {
    modelText = `${platform.name}${platform.implemented ? '' : '（待实现）'}`;
  }
  const model = node('td', modelText);
  const status = taskStatus(task);
  const state = node('td');
  state.append(node('span', labels[status] || status, `chip ${status}`));
  if (task.message) state.append(node('span', task.message, 'meta'));
  const controls = node('td');
  const buttons = node('div', '', 'row-actions');
  if (!busy.has(task.phase)) {
    buttons.append(action('编辑', () => showEditor(task)), action('立即执行', () => change(task, 'run')));
    if (task.turn_id && ['review', 'interrupted'].includes(task.result)) {
      buttons.append(action('核对状态', () => change(task, 'reconcile')));
    }
  }
  if (task.phase !== 'running') {
    const pausing = task.enabled || busy.has(task.phase);
    buttons.append(action(pausing ? '暂停' : '启用', () => change(task, 'toggle')));
  }
  if (isCodexTask && task.thread_id) {
    const link = node('a', '打开桌面会话', 'link');
    link.href = `codex://threads/${encodeURIComponent(task.thread_id)}`;
    buttons.append(link);
  }
  if (!busy.has(task.phase)) buttons.append(action('删除', () => change(task, 'delete')));
  controls.append(buttons);
  row.append(name, due, model, state, controls);
  return row;
}

function taskConversationInfo(task) {
  const platformId = task.platform || 'codex';
  if (platformId !== 'codex' && !task.project && !task.thread_id) {
    const platform = platformFor(platformId);
    return {key: `platform:${platformId}`, label: platform.name || platformId};
  }
  if (task.create_new) {
    return {key: `new:${task.id}`, label: task.session_name || task.name || '新建会话'};
  }
  return {key: task.thread_id || `task:${task.id}`, label: task.name || '未命名会话'};
}

function taskProjectKey(projectPath) {
  return projectPath || '__unknown__';
}

function conversationSelectionKey(projectPath, conversationKey) {
  return `${taskProjectKey(projectPath)}::${conversationKey}`;
}

function buildTaskGroups() {
  const projectMap = new Map();
  for (const task of tasks) {
    if (!taskMatchesPlatform(task)) continue;
    const projectPath = task.project || '';
    let project = projectMap.get(projectPath);
    if (!project) {
      project = {path: projectPath, name: projectNameFromPath(projectPath), conversations: new Map()};
      projectMap.set(projectPath, project);
    }
    const info = taskConversationInfo(task);
    let conversation = project.conversations.get(info.key);
    if (!conversation) {
      conversation = {key: info.key, label: info.label, tasks: []};
      project.conversations.set(info.key, conversation);
    }
    conversation.tasks.push(task);
  }
  for (const project of projectMap.values()) {
    let pending = 0;
    for (const conversation of project.conversations.values()) {
      conversation.selectionKey = conversationSelectionKey(project.path, conversation.key);
      conversation.pending = conversation.tasks.filter(isScheduledPendingTask).length;
      pending += conversation.pending;
    }
    project.pending = pending;
  }
  return [...projectMap.values()];
}

function findSelectedConversation(groups) {
  for (const project of groups) {
    for (const conversation of project.conversations.values()) {
      if (conversation.selectionKey === selectedConversationKey) {
        if (!taskTreeInitialized) {
          openTaskProjects.add(taskProjectKey(project.path));
          storeStoredSet(taskProjectStorage, openTaskProjects);
        }
        taskTreeInitialized = true;
        return {project, conversation};
      }
    }
  }
  if (groups.length) {
    const project = groups[0];
    const conversation = project.conversations.values().next().value;
    selectedConversationKey = conversation.selectionKey;
    storeStoredValue(selectedConversationStorage, selectedConversationKey);
    openTaskProjects.add(taskProjectKey(project.path));
    storeStoredSet(taskProjectStorage, openTaskProjects);
    taskTreeInitialized = true;
    return {project, conversation};
  }
  taskTreeInitialized = true;
  return null;
}

function renderConversationTree(groups, selected) {
  const tree = $('conversation-tree');
  const total = groups.reduce((sum, project) => sum + project.conversations.size, 0);
  showText('conversation-count', total ? `${total} 个会话` : '');
  if (!groups.length) {
    const scope = selectedPlatformFilter === 'all' ? '' :
      `当前平台（${platformFor(selectedPlatformFilter).name}）`;
    tree.replaceChildren(node('p', `${scope}还没有项目会话。新建任务后会显示在这里。`,
      'muted conversation-empty'));
    return;
  }
  const projectNodes = [];
  for (const project of groups) {
    const projectKey = taskProjectKey(project.path);
    const details = document.createElement('details');
    details.className = 'conversation-project';
    details.open = openTaskProjects.has(projectKey);
    details.addEventListener('toggle', () => {
      if (details.open) openTaskProjects.add(projectKey);
      else openTaskProjects.delete(projectKey);
      storeStoredSet(taskProjectStorage, openTaskProjects);
    });
    const summary = document.createElement('summary');
    const title = node('span', '', 'log-summary-title');
    title.append(node('strong', project.name), node('span', project.path || '没有关联项目', 'meta'));
    summary.append(title, node('span', `${project.pending} 个已安排未执行`, 'log-count'));
    details.append(summary);

    const list = node('div', '', 'conversation-list');
    for (const conversation of project.conversations.values()) {
      const button = node('button', '', 'conversation-item');
      button.type = 'button';
      const current = selected && selected.conversation.selectionKey === conversation.selectionKey;
      button.classList.toggle('current', current);
      if (current) button.setAttribute('aria-current', 'true');
      button.title = `${project.path} · ${conversation.label}`;
      button.append(node('span', conversation.label, 'conversation-name'),
        node('span', `${conversation.pending} 个已安排未执行`, 'conversation-meta'));
      button.addEventListener('click', () => {
        selectedConversationKey = conversation.selectionKey;
        storeStoredValue(selectedConversationStorage, selectedConversationKey);
        openTaskProjects.add(projectKey);
        storeStoredSet(taskProjectStorage, openTaskProjects);
        renderTasks();
      });
      list.append(button);
    }
    details.append(list);
    projectNodes.push(details);
  }
  tree.replaceChildren(...projectNodes);
}

function renderTasks() {
  const scopedTasks = tasks.filter(taskMatchesPlatform);
  const groups = buildTaskGroups();
  const selected = findSelectedConversation(groups);
  renderConversationTree(groups, selected);
  const visibleTasks = selected ? selected.conversation.tasks : [];
  $('tasks').replaceChildren(...visibleTasks.map(taskRow));
  $('task-table').hidden = !visibleTasks.length;
  $('empty').hidden = !!visibleTasks.length;
  if (!visibleTasks.length) {
    let title = '这个会话还没有任务';
    let note = '点击右上角「新建任务」为这个项目会话添加调度。';
    if (!tasks.length) {
      title = '还没有定时任务';
      note = '新建任务后，选择平台、项目、会话方式和执行时间。';
    } else if (!scopedTasks.length) {
      title = '当前平台还没有任务';
      note = '切换左侧运行平台，或点击右上角「新建任务」在当前平台下添加调度。';
    }
    $('empty').replaceChildren(node('strong', title), node('p', note));
  }
  if (selected) {
    showText('selected-conversation-title', selected.conversation.label);
    const location = selected.project.path
      ? `${selected.project.name} · ${selected.project.path}` : selected.project.name;
    showText('selected-conversation-path',
      `${location} · ${visibleTasks.length} 个任务 · ` +
      `${selected.conversation.pending} 个已安排未执行`);
  } else {
    showText('selected-conversation-title', '任务列表');
    showText('selected-conversation-path', '');
  }
  showText('count-scheduled', String(scopedTasks.filter(task => task.enabled && task.phase === 'idle').length));
  showText('count-waiting', String(scopedTasks.filter(task => task.phase === 'waiting').length));
  showText('count-running', String(scopedTasks.filter(task => task.phase === 'running').length));
}

function projectNameFromPath(path) {
  if (!path) return '未关联项目';
  const parts = path.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] || path;
}

function eventConversationKey(event, taskThreads) {
  if (event.thread_id) return event.thread_id;
  const threads = taskThreads.get(event.task_id);
  if (threads && threads.size === 1) return [...threads][0];
  return `task:${event.task_id}`;
}

function eventMatchesPlatform(event) {
  return selectedPlatformFilter === 'all' || (event.platform || 'codex') === selectedPlatformFilter;
}

function renderLogs(events) {
  events = events.filter(eventMatchesPlatform);
  const logs = $('logs');
  if (!events.length) {
    logs.replaceChildren(node('p', '暂无执行记录。', 'muted log-empty'));
    return;
  }
  const taskThreads = new Map();
  for (const event of events) {
    if (!event.thread_id) continue;
    let threads = taskThreads.get(event.task_id);
    if (!threads) {
      threads = new Set();
      taskThreads.set(event.task_id, threads);
    }
    threads.add(event.thread_id);
  }
  const projects = new Map();
  for (const event of events) {
    const projectPath = event.project || '';
    let project = projects.get(projectPath);
    if (!project) {
      project = {path: projectPath, name: projectNameFromPath(projectPath), count: 0, conversations: new Map()};
      projects.set(projectPath, project);
    }
    const conversationKey = eventConversationKey(event, taskThreads);
    let conversation = project.conversations.get(conversationKey);
    if (!conversation) {
      conversation = {key: conversationKey, label: event.conversation || event.name || '未命名会话', events: []};
      project.conversations.set(conversationKey, conversation);
    }
    conversation.events.push(event);
    project.count += 1;
  }
  const projectNodes = [];
  for (const [projectPath, project] of projects) {
    const projectDetails = document.createElement('details');
    projectDetails.className = 'log-project';
    const projectKey = projectPath || '__unknown__';
    projectDetails.open = openLogProjects.has(projectKey);
    projectDetails.addEventListener('toggle', () => {
      if (projectDetails.open) openLogProjects.add(projectKey);
      else openLogProjects.delete(projectKey);
    });
    const projectSummary = document.createElement('summary');
    const projectTitle = node('span', '', 'log-summary-title');
    projectTitle.append(node('strong', project.name), node('span', project.path || '没有关联项目', 'meta'));
    projectSummary.append(projectTitle,
      node('span', `${project.conversations.size} 个会话 · ${project.count} 条`, 'log-count'));
    projectDetails.append(projectSummary);

    const conversationList = node('ul', '', 'log-conversations');
    for (const conversation of project.conversations.values()) {
      const conversationItem = node('li');
      const conversationDetails = document.createElement('details');
      conversationDetails.className = 'log-conversation';
      const conversationKey = `${projectKey}::${conversation.key}`;
      conversationDetails.open = openLogConversations.has(conversationKey);
      conversationDetails.addEventListener('toggle', () => {
        if (conversationDetails.open) openLogConversations.add(conversationKey);
        else openLogConversations.delete(conversationKey);
      });
      const conversationSummary = document.createElement('summary');
      const conversationTitle = node('span', '', 'log-summary-title');
      conversationTitle.append(node('strong', conversation.label));
      if (!conversation.key.startsWith('task:')) {
        conversationTitle.append(node('span', `会话 ${conversation.key.slice(0, 8)}`, 'meta'));
      }
      conversationSummary.append(conversationTitle, node('span', `${conversation.events.length} 条`, 'log-count'));
      conversationDetails.append(conversationSummary);

      const entries = node('ol', '', 'log-entries');
      for (const event of conversation.events) {
        const entry = node('li');
        const header = node('div', '', 'log-header');
        const time = node('time', timestamp(event.at, true), 'muted');
        time.dateTime = new Date(event.at * 1000).toISOString();
        header.append(node('strong', event.name), node('span', labels[event.result] || event.result,
          `chip ${event.result}`), time);
        entry.append(header, node('p', event.message, 'muted'));
        entries.append(entry);
      }
      conversationDetails.append(entries);
      conversationItem.append(conversationDetails);
      conversationList.append(conversationItem);
    }
    projectDetails.append(conversationList);
    projectNodes.push(projectDetails);
  }
  logs.replaceChildren(...projectNodes);
}

function listProjectOptions(selected = fields.project.value) {
  const retained = editing?.project === selected ? selected : '';
  const available = projects.some(project => project.path === selected);
  selectOptions(fields.project, [new Option('选择已添加的项目', ''), ...projects.map(project =>
    new Option(`${project.name} · ${project.path}`, project.path))],
  available ? selected : retained);
  updateDesktopLink();
}

function updateDesktopLink() {
  const link = $('new-desktop-thread');
  const project = fields.project.value;
  link.hidden = !project || fields.session_mode.value === 'new' || editorPlatform() !== 'codex';
  if (project) link.href = `codex://threads/new?path=${encodeURIComponent(project)}`;
}

function renderProjects() {
  const rows = projects.map(project => {
    const row = node('li', '', 'project-row');
    const details = node('div');
    details.append(node('strong', project.name), node('span', project.path, 'meta'));
    row.append(details, action('移出列表', () => removeProject(project)));
    return row;
  });
  const empty = node('li', '', 'empty');
  empty.append(node('strong', '还没有项目目录'), node('p', '点击「从 Codex 导入」自动添加 Codex 中的项目。'));
  $('project-list').replaceChildren(...(rows.length ? rows : [empty]));
  showText('project-count', `${projects.length} 个目录`);
}

async function removeProject(project) {
  if (!confirm(`将「${project.name}」移出项目列表？`)) return;
  try {
    await api(`projects/${project.id}`, 'DELETE');
    showText('notice', '项目目录已移出列表。', true);
    await refresh();
  } catch (error) {
    showText('notice', error.message, true);
  }
}

async function pickProject(inEditor) {
  const feedback = inEditor ? 'conversation-note' : 'notice';
  const editorWasOpen = inEditor && $('editor').open;
  $('add-project').disabled = $('add-editor-project').disabled = true;
  showText(feedback, '请在系统窗口中选择项目文件夹。', feedback === 'notice');
  try {
    const project = await api('projects/pick', 'POST', {}, 310000);
    if (!project) {
      showText(feedback, '已取消目录选择。', feedback === 'notice');
      return;
    }
    await refresh();
    if (editorWasOpen && $('editor').open) {
      if (!projects.some(item => item.id === project.id)) projects.push(project);
      const changed = fields.project.value !== project.path;
      listProjectOptions(project.path);
      if (changed) projectChanged();
      else showText('conversation-note', `已选中「${project.name}」。`);
    } else {
      showText('notice', `已添加「${project.name}」。`, true);
    }
  } catch (error) {
    showText(feedback, error.message, feedback === 'notice');
  } finally {
    $('add-project').disabled = $('add-editor-project').disabled = false;
  }
}

async function importCodexProjects() {
  const button = $('import-codex-projects');
  button.disabled = true;
  showText('notice', '正在读取 Codex 项目…', true);
  try {
    const result = await api('projects/import-codex', 'POST', {}, 65000);
    await refresh();
    const added = result.added?.length || 0;
    const skipped = result.skipped?.length || 0;
    if (added) {
      showText('notice', `已从 Codex 导入 ${added} 个项目${skipped ? `，${skipped} 个已存在` : ''}。`, true);
    } else if (skipped) {
      showText('notice', `Codex 中的 ${skipped} 个项目都已添加。`, true);
    } else {
      showText('notice', 'Codex 中没有找到可导入的项目。', true);
    }
  } catch (error) {
    showText('notice', error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function refresh() {
  const sequence = ++requestSequence;
  try {
    const state = await api('state');
    if (sequence < renderedSequence) return;
    renderedSequence = sequence;
    $('connection').classList.add('online');
    showText('service-label', '本地服务运行中');
    const key = JSON.stringify(state);
    if (snapshot === key) return;
    snapshot = key;
    tasks = state.tasks;
    projects = state.projects;
    lastEvents = state.events;
    const match = /^([+-]\d\d)(\d\d)$/.exec(state.timezone);
    showText('timezone', match ? `本机时间 UTC${match[1]}:${match[2]}` : '本机时间');
    renderTasks();
    renderLogs(lastEvents);
    renderProjects();
    if (fields.project.value && !projects.some(project => project.path === fields.project.value) &&
        fields.project.value !== editing?.project) {
      listProjectOptions('');
      projectChanged();
    } else {
      listProjectOptions();
    }
  } catch (error) {
    if (sequence < renderedSequence) return;
    $('connection').classList.remove('online');
    showText('service-label', '本地服务未连接');
    if (!snapshot) $('empty').replaceChildren(node('strong', error.message));
  }
}

async function change(task, command) {
  const confirmed = task.phase === 'review' && ['run', 'toggle'].includes(command);
  if (confirmed && !confirm('请先检查原桌面会话，确认可以再次发送。继续操作？')) return;
  if (command === 'delete' && !confirm(`删除任务「${task.name}」？`)) return;
  try {
    if (command === 'delete') await api(`tasks/${task.id}`, 'DELETE');
    else await api(`tasks/${task.id}/${command}`, 'POST', {confirmed});
    showText('notice', '', true);
    await refresh();
  } catch (error) {
    showText('notice', error.message, true);
  }
}

function selectOptions(element, options, selected, retainedText) {
  if (selected && !options.some(option => option.value === selected)) {
    options.push(new Option(retainedText || selected, selected));
  }
  element.replaceChildren(...options);
  element.value = selected || '';
}

function platformFor(platformId) {
  const id = platformId || 'codex';
  return platforms.find(item => item.id === id) || {
    id, name: id, implemented: id === 'codex',
    supports_reset_schedule: id === 'codex', description: '',
  };
}

function editorPlatform() {
  if (editing) return editing.platform || 'codex';
  return selectedPlatformFilter === 'all' ? 'codex' : selectedPlatformFilter;
}

function taskMatchesPlatform(task) {
  return selectedPlatformFilter === 'all' || (task.platform || 'codex') === selectedPlatformFilter;
}

function showPlatformFilterOptions() {
  const select = $('platform-filter');
  const ids = new Set(['all', ...platforms.map(item => item.id)]);
  if (!ids.has(selectedPlatformFilter)) {
    selectedPlatformFilter = 'all';
    storeStoredValue(platformFilterStorage, selectedPlatformFilter);
  }
  selectOptions(select, [new Option('全部平台', 'all'), ...platforms.map(item =>
    new Option(item.implemented ? item.name : `${item.name}（待实现）`, item.id))],
  selectedPlatformFilter);
}

function currentPlatformMenu() {
  const fallback = platformFor('codex').menu || [
    {id: 'tasks', label: '任务调度', description: ''},
  ];
  if (selectedPlatformFilter === 'all') {
    const merged = new Map();
    for (const platform of platforms) {
      for (const item of platform.menu || []) {
        if (!merged.has(item.id)) merged.set(item.id, item);
      }
    }
    return merged.size ? [...merged.values()] : fallback;
  }
  const platform = platformFor(selectedPlatformFilter);
  return platform.menu && platform.menu.length ? platform.menu : fallback;
}

function applyView() {
  const menu = currentPlatformMenu();
  const item = menu.find(entry => entry.id === currentView) || menu[0] ||
    {id: 'tasks', label: '任务调度', description: ''};
  currentView = item.id;
  for (const key of ['tasks', 'projects', 'logs']) {
    const view = $(`${key}-view`);
    if (view) view.hidden = key !== item.id;
  }
  $('new-task').hidden = item.id !== 'tasks';
  $('add-project').hidden = item.id !== 'projects';
  $('import-codex-projects').hidden = item.id !== 'projects';
  showText('heading', item.label);
  showText('subtitle', item.description || '');
  showText('notice', '', true);
  document.querySelectorAll('#main-nav [data-view]').forEach(button => {
    const selected = button.dataset.view === currentView;
    button.classList.toggle('nav-current', selected);
    if (selected) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });
}

function renderNav() {
  const menu = currentPlatformMenu();
  if (!menu.some(item => item.id === currentView)) currentView = menu[0]?.id || 'tasks';
  const nav = $('main-nav');
  nav.replaceChildren(...menu.map(item => {
    const button = node('button', item.label);
    button.type = 'button';
    button.dataset.view = item.id;
    button.addEventListener('click', () => {
      currentView = item.id;
      applyView();
    });
    return button;
  }));
  applyView();
}

async function loadPlatforms() {
  try {
    const list = await api('platforms');
    if (Array.isArray(list) && list.length) platforms = list;
  } catch {}
  showPlatformFilterOptions();
  renderNav();
  renderTasks();
  renderLogs(lastEvents);
  if ($('editor').open) updateFields();
}

function showModelOptions(selected) {
  const createNew = fields.session_mode.value === 'new';
  selectOptions(fields.model, [new Option(createNew ? 'Codex 默认模型' : '沿用桌面会话模型', ''), ...models.map(item =>
    new Option(item.default ? `${item.name}（默认）` : item.name, item.id))], selected);
}

async function loadModels() {
  $('load-models').disabled = true;
  showText('model-note', '正在读取 Codex 模型…');
  try {
    models = await api('models');
    showModelOptions(fields.model.value);
    renderTasks();
    showText('model-note', models.length ? '' : 'Codex 暂未列出模型，可沿用桌面会话模型。');
  } catch (error) {
    showText('model-note', error.message);
  } finally {
    $('load-models').disabled = false;
  }
}

async function loadThreads() {
  const project = fields.project.value.trim();
  if (!project) return showText('conversation-note', '请先选择项目目录。');
  if (editorPlatform() !== 'codex') return;
  if (fields.session_mode.value === 'new') return;
  const generation = ++projectGeneration;
  $('load-threads').disabled = true;
  showText('conversation-note', '正在读取项目会话…');
  try {
    const threads = await api(`threads?project=${encodeURIComponent(project)}`);
    if (generation !== projectGeneration) return;
    selectOptions(fields.thread_id, [new Option('请选择桌面会话', ''), ...threads.map(thread =>
      new Option(`${thread.name.slice(0, 75)} [${thread.id.slice(0, 8)}]${thread.model ? ` · ${thread.model}` : ''}`, thread.id))],
    fields.thread_id.value, editing ? `已保存的会话 [${fields.thread_id.value.slice(0, 8)}]` : '');
    showText('conversation-note', threads.length ? `找到 ${threads.length} 个会话。` :
      '未找到已有会话，可以改用「新建项目会话」，到点由桌面端自动创建。');
  } catch (error) {
    if (generation === projectGeneration) showText('conversation-note', error.message);
  } finally {
    if (generation === projectGeneration) $('load-threads').disabled = false;
  }
}

function projectChanged() {
  ++projectGeneration;
  $('load-threads').disabled = false;
  selectOptions(fields.thread_id, [new Option('请选择桌面会话', '')]);
  updateDesktopLink();
  if (!fields.project.value) {
    showText('conversation-note', '在项目管理中添加目录后，即可选择项目。');
  } else if (fields.session_mode.value === 'new') {
    showText('conversation-note', '到点会自动创建新会话，无需提前在桌面端操作。');
  } else {
    loadThreads();
  }
}

function updateFields() {
  const platformId = editorPlatform();
  const platform = platformFor(platformId);
  const isCodex = platformId === 'codex';
  const createNew = isCodex && fields.session_mode.value === 'new';
  const resetAllowed = Boolean(platform.supports_reset_schedule);
  fields.mode.querySelector('[value="reset"]').disabled = !resetAllowed;
  if (!resetAllowed && fields.mode.value === 'reset') fields.mode.value = 'once';
  $('codex-fields').hidden = !isCodex;
  $('platform-note').hidden = isCodex;
  if (!isCodex) {
    $('platform-note').textContent = platform.implemented
      ? `${platform.name} 适配器已注册，但当前网页面板尚未提供该平台的专属配置项。`
      : `${platform.name} 平台适配器尚未实现。任务会保存为暂停状态；可在 scheduler_app/platforms/${platformId}.py 中实现后启用。`;
  } else if (!editing && selectedPlatformFilter === 'all') {
    $('platform-note').hidden = false;
    $('platform-note').textContent = '当前为全部平台筛选，新任务默认使用 Codex；如需创建其他平台任务，请先在左侧选择对应平台。';
  }
  fields.project.required = isCodex;
  fields.session_name.required = createNew;
  fields.thread_id.required = isCodex && !createNew;
  $('session-name-field').hidden = !createNew;
  $('thread-field').hidden = !isCodex || createNew;
  $('load-threads').hidden = !isCodex || createNew;
  $('model-label').textContent = createNew ? '会话模型' : '切换模型（可选）';
  $('session-note').textContent = createNew ?
    '到点且额度恢复后，Codex 桌面端会在所选项目下创建新会话，以该名称保存，并把提示词作为第一条消息发送。' :
    '任务沿用桌面会话的权限；如果选择了模型，执行前会自动把 Codex 桌面端切换到该模型，不选择则沿用原会话模型。';
  if (isCodex) showModelOptions(fields.model.value);
  updateDesktopLink();
  $('window-field').hidden = fields.mode.value !== 'reset';
  $('once-field').hidden = fields.mode.value !== 'once';
  $('daily-field').hidden = fields.mode.value !== 'daily';
  fields.once.required = fields.mode.value === 'once';
  fields.daily.required = fields.mode.value === 'daily';
  fields.enabled.disabled = !platform.implemented;
  if (!platform.implemented) fields.enabled.checked = false;
}

function sessionModeChanged() {
  ++projectGeneration;
  $('load-threads').disabled = false;
  selectOptions(fields.thread_id, [new Option('请选择桌面会话', '')]);
  updateFields();
  if (editorPlatform() !== 'codex') return;
  if (fields.session_mode.value === 'existing' && fields.project.value) {
    loadThreads();
  } else if (fields.session_mode.value === 'new') {
    showText('conversation-note', fields.project.value ?
      '到点会自动创建新会话，无需提前在桌面端操作。' : '请先选择项目目录。');
  }
}

function showEditor(task = null) {
  editing = task;
  ++projectGeneration;
  $('load-threads').disabled = false;
  form.reset();
  fields.once.value = localInput(new Date(Date.now() + 3_600_000));
  fields.session_mode.value = 'new';
  showText('form-error', '', true);
  showText('conversation-note', '选择项目后自动读取会话。');
  showText('model-note', '');
  showText('editor-title', task ? '编辑任务' : '新建任务');
  const keys = ['name', 'mode', 'window', 'prompt', 'session_name'];
  if (task) {
    for (const key of keys) {
      if (task[key] !== undefined && task[key] !== null) fields[key].value = task[key];
    }
    fields.session_mode.value = task.create_new ? 'new' : 'existing';
    fields.enabled.checked = task.enabled;
    if (task.mode === 'once') fields.once.value = task.when;
    if (task.mode === 'daily') fields.daily.value = task.when;
  }
  listProjectOptions(task?.project || '');
  selectOptions(fields.thread_id, [new Option('请选择桌面会话', '')], task?.thread_id,
    task?.thread_id ? `已保存的会话 [${task.thread_id.slice(0, 8)}]` : '');
  if (editorPlatform() === 'codex') showModelOptions(task?.model);
  updateFields();
  $('editor').showModal();
  const isCodex = editorPlatform() === 'codex';
  if (isCodex && !models.length && !$('load-models').disabled) loadModels();
  if (isCodex && fields.session_mode.value === 'existing' && fields.project.value) {
    loadThreads();
  } else if (isCodex) {
    showText('conversation-note', fields.project.value ?
      '到点会自动创建新会话，无需提前在桌面端操作。' : '请先选择项目目录。');
  } else {
    showText('conversation-note', '');
    showText('model-note', '');
  }
}

async function saveTask(event) {
  event.preventDefault();
  $('save-task').disabled = true;
  showText('form-error', '', true);
  const mode = fields.mode.value;
  const platformId = editorPlatform();
  const platform = platformFor(platformId);
  const isCodex = platformId === 'codex';
  const createNew = isCodex && fields.session_mode.value === 'new';
  const data = Object.fromEntries(['name', 'mode', 'window', 'prompt']
    .map(key => [key, fields[key].value]));
  data.platform = platformId;
  data.project = isCodex ? fields.project.value : '';
  data.model = isCodex ? fields.model.value : '';
  data.create_new = createNew;
  data.session_name = createNew ? fields.session_name.value : '';
  data.thread_id = isCodex ?
    (createNew ? (editing?.create_new ? editing.thread_id : '') : fields.thread_id.value) : '';
  data.when = mode === 'reset' ? '' : fields[mode].value;
  data.enabled = platform.implemented ? fields.enabled.checked : false;
  try {
    const saved = editing ? await api(`tasks/${editing.id}`, 'PATCH', data) : await api('tasks', 'POST', data);
    const info = taskConversationInfo(saved);
    selectedConversationKey = conversationSelectionKey(saved.project || '', info.key);
    storeStoredValue(selectedConversationStorage, selectedConversationKey);
    openTaskProjects.add(taskProjectKey(saved.project || ''));
    storeStoredSet(taskProjectStorage, openTaskProjects);
    $('editor').close();
    await refresh();
  } catch (error) {
    showText('form-error', error.message, true);
  } finally {
    $('save-task').disabled = false;
  }
}

async function loadQuota() {
  const body = $('quota-body');
  body.replaceChildren(node('p', '正在查询 Codex 额度…'));
  $('refresh-quota').disabled = true;
  try {
    const limits = await api('quota');
    const cards = limits.windows.map(window => {
      const card = node('div', '', 'quota-card');
      card.append(node('strong', window.label));
      if (window.remainingPercent === null) {
        card.append(node('p', '暂未报告剩余额度', 'muted'));
      } else {
        const percent = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2}).format(window.remainingPercent);
        const progress = node('progress');
        progress.value = window.remainingPercent;
        progress.max = 100;
        progress.setAttribute('aria-label', window.label);
        card.append(node('p', `${percent}%`, 'quota-value'), progress);
      }
      card.append(node('p', `下次重置 ${timestamp(window.resetsAt) || '尚未报告'}`, 'muted'));
      return card;
    });
    body.replaceChildren(...cards, node('p', '5 小时和每周额度分别计量，各有重置时间。', 'muted'));
    if (limits.allowed === false) body.append(node('p', '当前 Codex 额度暂不可用。', 'error'));
  } catch (error) {
    body.replaceChildren(node('p', error.message, 'error'));
  } finally {
    $('refresh-quota').disabled = false;
  }
}

document.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => $(button.dataset.close).close()));
$('new-task').addEventListener('click', () => showEditor());
$('add-project').addEventListener('click', () => pickProject(false));
$('import-codex-projects').addEventListener('click', importCodexProjects);
$('add-editor-project').addEventListener('click', () => pickProject(true));
$('show-quota').addEventListener('click', () => { $('quota-dialog').showModal(); loadQuota(); });
$('refresh-quota').addEventListener('click', loadQuota);
$('load-threads').addEventListener('click', loadThreads);
$('load-models').addEventListener('click', loadModels);
$('platform-filter').addEventListener('change', () => {
  selectedPlatformFilter = $('platform-filter').value || 'all';
  storeStoredValue(platformFilterStorage, selectedPlatformFilter);
  showPlatformFilterOptions();
  renderNav();
  renderTasks();
  renderLogs(lastEvents);
});
fields.session_mode.addEventListener('change', sessionModeChanged);
fields.mode.addEventListener('change', updateFields);
fields.project.addEventListener('change', projectChanged);
form.addEventListener('submit', saveTask);
showPlatformFilterOptions();
renderNav();
loadPlatforms();
refresh();
setInterval(refresh, 3000);
