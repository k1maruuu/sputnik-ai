const byId = (id) => document.getElementById(id);
const integers = new Intl.NumberFormat('ru-RU');
const shortNumbers = new Intl.NumberFormat('ru-RU', { notation: 'compact' });
const dayLabels = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', timeZone: 'UTC' });
const number = (value) => value === null || value === undefined ? '—' : integers.format(value);
const titles = {
  overview: ['Обзор', 'Расход GigaChat и активность семей'],
  groups: ['Семьи', 'Участники и активность каждой семьи'],
  students: ['Школьники', 'Активность агента и завершённые занятия'],
};
const statuses = {
  completed: 'Завершён', partial: 'Частично', failed: 'Ошибка',
  waiting: 'Ожидает ответа', running: 'В работе', cancelled: 'Отменён',
};
const scenarios = {
  school_plan: 'План на день', after_school: 'Поручение после уроков',
  diary_lesson: 'Подготовка к уроку', morning_summary: 'Утренняя сводка',
  family: 'Семья', calendar: 'Календарь', tutor: 'Репетитор',
};
let view = 'overview';
let page = 1;
let family = null;
let request;
let chartData;
let timeZone = 'Asia/Yakutsk';

function node(tag, value, className) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  if (className) element.className = className;
  return element;
}

function text(id, value) { byId(id).textContent = value; }

function time(value) {
  if (!value) return '—';
  return new Intl.DateTimeFormat('ru-RU', { dateStyle: 'short', timeStyle: 'short', timeZone }).format(new Date(value));
}

function setRows(target, items, render, columns, empty) {
  if (items.length) {
    byId(target).replaceChildren(...items.map(render));
    return;
  }
  const cell = node('td', empty, 'empty');
  cell.colSpan = columns;
  const row = node('tr');
  row.append(cell);
  byId(target).replaceChildren(row);
}

function rowOf(...cells) {
  const row = node('tr');
  for (const cell of cells) {
    const td = cell instanceof HTMLElement ? cell : node('td', cell);
    row.append(td);
  }
  return row;
}

function numeric(value) { return node('td', number(value), 'numeric'); }

function withChild(child) {
  const td = node('td');
  td.append(child);
  return td;
}

function familyLabel(id) { return `Семья №${id}`; }

function familyLink(id) {
  const link = node('button', familyLabel(id), 'link-button');
  link.addEventListener('click', () => openView('students', id));
  return withChild(link);
}

function chart() {
  if (!chartData || view !== 'overview') return;
  const { daily, from, to } = chartData;
  const canvas = byId('trend');
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const byDay = new Map(daily.map(({ day, tokens }) => [day, tokens]));
  const days = [];
  const end = Date.parse(to);
  for (let day = Date.parse(from); day <= end; day += 86400000) {
    days.push({ day, tokens: byDay.get(new Date(day).toISOString().slice(0, 10)) || 0 });
  }
  const max = Math.max(0, ...days.map(({ tokens }) => tokens));
  byId('chart-empty').hidden = max !== 0;
  canvas.setAttribute('aria-label', days.map(({ day, tokens }) => `${dayLabels.format(day)}: ${number(tokens)}`).join('; '));
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext('2d');
  if (!ctx || !max) return;
  ctx.scale(ratio, ratio);
  const top = 14, left = 51, bottom = height - 31, plot = width - left - 12;
  const power = 10 ** Math.floor(Math.log10(max));
  const ceiling = Math.ceil(max / power) * power;
  ctx.font = '12px system-ui';
  ctx.textBaseline = 'middle';
  for (let line = 0; line <= 4; line++) {
    const y = bottom - line / 4 * (bottom - top);
    ctx.strokeStyle = '#e0e8f4';
    ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(width - 8, y); ctx.stroke();
    ctx.fillStyle = '#4a5d77';
    ctx.textAlign = 'right';
    ctx.fillText(shortNumbers.format(Math.round(ceiling * line / 4)), left - 8, y);
  }
  const spacing = plot / days.length;
  const barWidth = Math.min(42, spacing * .63);
  const labelStep = Math.max(1, Math.ceil(62 / spacing));
  days.forEach(({ day, tokens }, index) => {
    const x = left + (index + .5) * spacing;
    const size = tokens / ceiling * (bottom - top);
    ctx.fillStyle = index === days.length - 1 ? '#167c77' : '#376bd2';
    if (size) ctx.fillRect(x - barWidth / 2, bottom - size, barWidth, size);
    if (index % labelStep === 0) {
      ctx.textAlign = 'center'; ctx.fillStyle = '#4a5d77';
      ctx.fillText(dayLabels.format(day), x, bottom + 16);
    }
  });
}

function renderOverview(data) {
  const { summary, models, largest } = data;
  text('token-count', number(summary.tokens));
  text('token-note', summary.unknown_usage ? `Без данных по ${number(summary.unknown_usage)} вызовам` : 'По сохранённым ответам API');
  text('call-count', number(summary.calls));
  text('call-note', summary.runs ? `${number(Math.round(summary.calls / summary.runs * 10) / 10)} на сообщение в среднем` : 'В выбранном периоде');
  text('run-count', number(summary.runs));
  text('run-note', `${number(summary.issues)} с ошибкой или частичным результатом`);
  text('chart-period', `${dayLabels.format(Date.parse(data.from))} — ${dayLabels.format(Date.parse(data.to))} · ${data.timezone}`);
  const total = models.reduce((sum, item) => sum + (item.tokens || 0), 0);
  byId('models').replaceChildren(...(models.length ? models.map((model) => {
    const item = node('div', undefined, 'model');
    const heading = node('div', undefined, 'model-title');
    const share = total ? Math.round((model.tokens || 0) / total * 100) : 0;
    heading.append(node('strong', model.name), node('span', `${number(model.tokens)} · ${share}%`));
    const bar = node('progress');
    bar.max = 100; bar.value = share;
    bar.setAttribute('aria-label', `Доля токенов ${model.name}`);
    const split = model.split_calls ? ` · вход ${number(model.input_tokens)} / выход ${number(model.output_tokens)} (${number(model.split_calls)} с разбивкой)` : '';
    item.append(heading, bar, node('small', `Вызовы ${number(model.calls)}${split}`));
    return item;
  }) : [node('p', 'За этот период данных о моделях нет.', 'empty')]));
  setRows('largest', largest, (item) => {
    const label = statuses[item.status] || 'Другой';
    const scenario = scenarios[item.scenario] || (item.agents || []).map((agent) => scenarios[agent]).filter(Boolean).join(' · ') || 'Общий запрос';
    return rowOf(time(item.created_at), familyLink(item.family_id), scenario,
      withChild(node('span', label, `chip ${statuses[item.status] ? item.status : ''}`)),
      numeric(item.calls), numeric(item.tokens));
  }, 6, 'За этот период запросов к моделям нет.');
  chartData = data;
  chart();
}

function renderDirectory(data) {
  const section = byId(view);
  if (view === 'groups') {
    setRows('group-rows', data.items, (item) => rowOf(familyLink(item.id),
      withChild(node('span', item.is_demo ? 'Демо' : 'Обычная', 'chip')),
      numeric(item.parents), numeric(item.students), numeric(item.runs), numeric(item.tokens), time(item.last_active)),
    7, 'Семей пока нет.');
  } else {
    text('family-filter', family ? familyLabel(family) : 'Все семьи');
    byId('clear-family').hidden = !family;
    setRows('student-rows', data.items, (item) => rowOf(`Школьник ${item.student}`, familyLabel(item.family_id),
      item.grade === null ? '—' : `${item.grade} класс`, numeric(item.runs), numeric(item.tokens),
      numeric(item.completed_lessons), time(item.last_active)), 7, 'В списке пока нет школьников.');
  }
  section.querySelector('[data-page-number]').textContent = `Страница ${page}`;
  section.querySelector('[data-page="prev"]').disabled = page <= 1;
  section.querySelector('[data-page="next"]').disabled = !data.has_next;
}

async function fetchJSON(url, signal) {
  const response = await fetch(url, { signal, cache: 'no-store' });
  if (!response.ok) throw new Error(response.status === 401 ? 'Требуется вход администратора.' : 'Сервис временно недоступен.');
  return response.json();
}

async function loadQuota(signal) {
  try {
    const quota = await fetchJSON('/api/quota', signal);
    text('quota-tokens', number(quota.tokens));
    text('quota-note', quota.status === 'available' ? `${number(quota.requests)} запросов осталось` : 'GigaChat не вернул остаток');
  } catch (error) {
    if (!signal.aborted) { text('quota-tokens', '—'); text('quota-note', 'Квота временно недоступна'); }
  }
}

async function load() {
  request?.abort();
  request = new AbortController();
  const { signal } = request;
  const feedback = byId('feedback');
  feedback.dataset.error = 'false';
  feedback.textContent = 'Загрузка данных…';
  byId('refresh').disabled = true;
  byId(view).querySelectorAll('[data-page]').forEach((button) => { button.disabled = true; });
  const params = new URLSearchParams({ days: byId('days').value });
  if (view !== 'overview') params.set('page', page);
  if (view === 'students' && family) params.set('family_id', family);
  if (view === 'overview') void loadQuota(signal);
  try {
    const data = await fetchJSON(`/api/${view}?${params}`, signal);
    if (signal.aborted) return;
    timeZone = data.timezone;
    if (view === 'overview') renderOverview(data); else renderDirectory(data);
    feedback.textContent = `Обновлено ${time(new Date())}`;
  } catch (error) {
    if (signal.aborted) return;
    feedback.dataset.error = 'true';
    feedback.textContent = `${error.message} Нажмите «Обновить», чтобы повторить.`;
  } finally {
    if (!signal.aborted) byId('refresh').disabled = false;
  }
}

function openView(next, familyId = null) {
  view = next; page = 1; family = familyId;
  for (const key of Object.keys(titles)) byId(key).hidden = key !== view;
  for (const button of document.querySelectorAll('[data-view]')) {
    if (button.dataset.view === view) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  text('page-title', titles[view][0]);
  text('page-note', titles[view][1]);
  void load();
}

document.querySelectorAll('[data-view]').forEach((button) => button.addEventListener('click', () => openView(button.dataset.view)));
document.querySelectorAll('[data-page]').forEach((button) => button.addEventListener('click', () => {
  page += button.dataset.page === 'next' ? 1 : -1;
  void load();
}));
byId('clear-family').addEventListener('click', () => openView('students'));
byId('refresh').addEventListener('click', load);
byId('days').addEventListener('change', () => { page = 1; void load(); });
new ResizeObserver(chart).observe(byId('trend'));
void load();
