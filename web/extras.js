// Extras on top of the pages: range buttons, fall from the top, money-in calendar, gold bond timeline,
// jump-anywhere search, column picker and swipe between holdings. Loaded after app.js.
(function () {
  const P = window.P, $ = P.$, esc = P.esc, inr = P.inr, pct = P.pct, sign = P.sign;
  const store = {
    get: (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch (e) { return d; } },
    set: (k, v) => localStorage.setItem(k, JSON.stringify(v)),
  };
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const route = () => decodeURIComponent(location.hash.replace(/^#\/?/, '')).split('/');
  const fmtMonth = (y, m) => `${MONTHS[m]} ${y}`;

  // ---------- date range buttons on time charts ----------
  const RANGES = [['1M', 30], ['6M', 182], ['1Y', 365], ['3Y', 1095], ['All', 0]];
  let ranged = [];
  const extent = (c) => {
    const ds = [];
    if (!c || c.isDisposed()) return null;
    (c.getOption().series || []).forEach((s) => (s.data || []).forEach((d) => { const v = Array.isArray(d) ? d[0] : d && d.value && d.value[0]; if (v) ds.push(v); }));
    ds.sort();
    return ds.length ? [ds[0], ds[ds.length - 1]] : null;
  };
  const applyRange = (c, days) => {
    const e = extent(c);
    if (!e || c.isDisposed()) return;
    const end = Date.parse(e[1]);
    [0, 1].forEach((i) => c.dispatchAction(days
      ? { type: 'dataZoom', dataZoomIndex: i, startValue: end - days * 864e5, endValue: end }
      : { type: 'dataZoom', dataZoomIndex: i, start: 0, end: 100 }));
  };
  P.addRange = (c, el) => {
    const head = el.closest('.card') && el.closest('.card').querySelector('.card-head');
    if (!c || !head) return;
    ranged = ranged.filter((x) => !x.isDisposed());
    ranged.push(c);
    const box = document.createElement('div');
    box.className = 'ranges';
    const saved = store.get('range', 'All');
    box.innerHTML = RANGES.map(([l]) => `<button type="button" class="${l === saved ? 'on' : ''}" data-r="${l}">${l}</button>`).join('');
    head.appendChild(box);
    const days = (l) => RANGES.find((r) => r[0] === l)[1];
    box.onclick = (e) => {
      const b = e.target.closest('button');
      if (!b) return;
      store.set('range', b.dataset.r);
      document.querySelectorAll('.ranges').forEach((r) => r.querySelectorAll('button').forEach((x) => x.classList.toggle('on', x.dataset.r === b.dataset.r)));
      ranged.forEach((ch) => applyRange(ch, days(b.dataset.r)));
    };
    if (saved !== 'All') setTimeout(() => applyRange(c, days(saved)), 0);
  };
  ['valueChart', 'priceChart'].forEach((fn) => {
    const orig = P[fn];
    P[fn] = function (el, ...rest) {
      const n = P.charts.length;
      const r = orig.call(this, el, ...rest);
      if (P.charts.length > n) P.addRange(P.charts[P.charts.length - 1], el);
      return r;
    };
  });

  // ---------- fall from the top ----------
  const ddSeries = (pts) => { let top = -Infinity; return pts.map(([d, v]) => { top = Math.max(top, v); return [d, top ? v / top - 1 : 0]; }); };
  const ddChart = (el, data, note) => {
    const c = P.newChart(el);
    if (!c || !data.length) return;
    const red = P.css('--down');
    c.setOption({
      animation: false, grid: { left: 56, right: 14, top: 10, bottom: 56 },
      tooltip: { trigger: 'axis', backgroundColor: P.css('--card'), borderColor: P.css('--line'), textStyle: { color: P.css('--text'), fontSize: 12 },
        formatter: (ps) => `<b>${P.date(ps[0].value[0])}</b><br/>${pct(ps[0].value[1]).replace('+', '')} from the top${note ? `<br/><small>${note}</small>` : ''}` },
      xAxis: { type: 'time', axisLine: { lineStyle: { color: P.css('--line') } }, axisLabel: { color: P.css('--muted') }, splitLine: { show: false } },
      yAxis: { type: 'value', max: 0, axisLabel: { color: P.css('--muted'), formatter: (v) => (v * 100).toFixed(0) + '%' }, splitLine: { lineStyle: { color: P.css('--line') } } },
      dataZoom: [{ type: 'inside', filterMode: 'none' }, { type: 'slider', filterMode: 'none', height: 20, bottom: 10, borderColor: P.css('--line'), textStyle: { color: P.css('--muted') } }],
      series: [{ name: 'From top', type: 'line', showSymbol: false, data, lineStyle: { width: 1.6, color: red }, itemStyle: { color: red },
        areaStyle: { color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [{ offset: 0, color: red + '00' }, { offset: 1, color: red + '40' }]) } }],
    });
    ranged.push(c);
    const saved = store.get('range', 'All');
    if (saved !== 'All') setTimeout(() => applyRange(c, RANGES.find((r) => r[0] === saved)[1]), 0);
  };
  const card = (title, sub, inner, id) => `<div class="card" ${id ? `id="${id}"` : ''}><div class="card-head"><b>${title}</b><span class="muted">${sub || ''}</span></div>${inner}</div>`;

  // Portfolio: money in the market, with what you put in taken out of each day's change
  const portfolioIndex = (series) => {
    let idx = 100;
    const out = series.length ? [[series[0][0], idx]] : [];
    for (let i = 1; i < series.length; i++) {
      const prev = series[i - 1][2], flow = series[i][1] - series[i - 1][1];
      if (prev > 0) idx *= 1 + (series[i][2] - prev - flow) / prev;
      out.push([series[i][0], idx]);
    }
    return out;
  };

  // ---------- money-in calendar ----------
  const monthlyFlows = () => {
    const m = {};
    P.DATA.holdings.forEach((h) => h.orders.filter((o) => !o.outside).forEach((o) => {
      const k = o.date.slice(0, 7);
      m[k] = m[k] || { buy: 0, sell: 0 };
      m[k][o.type === 'BUY' ? 'buy' : 'sell'] += o.qty * o.price;
    }));
    return m;
  };
  const short = (v) => (v >= 1e7 ? '₹' + (v / 1e7).toFixed(1) + ' Cr' : v >= 1e5 ? '₹' + (v / 1e5).toFixed(1) + ' L' : v >= 1e3 ? '₹' + (v / 1e3).toFixed(1) + 'k' : '₹' + Math.round(v));
  const calendar = () => {
    const m = monthlyFlows(), keys = Object.keys(m).sort();
    if (!keys.length) return '';
    const y0 = +keys[0].slice(0, 4), y1 = new Date().getFullYear();
    const mode = store.get('calMode', 'buy');
    const val = (k) => { const v = m[k] || { buy: 0, sell: 0 }; return mode === 'buy' ? v.buy : mode === 'sell' ? v.sell : v.buy - v.sell; };
    const max = Math.max(1, ...keys.map((k) => Math.abs(val(k))));
    let rows = '';
    for (let y = y0; y <= y1; y++) {
      rows += `<tr><th>${y}</th>` + MONTHS.map((_, i) => {
        const k = `${y}-${String(i + 1).padStart(2, '0')}`, v = val(k);
        const red = mode === 'sell' || (mode === 'net' && v < 0);
        const a = v ? 0.12 + 0.78 * Math.abs(v) / max : 0;
        return `<td><button type="button" class="cal ${v ? '' : 'zero'}" data-k="${k}" title="${fmtMonth(y, i)}: ${inr(v, 0)}" style="${v ? `background:color-mix(in srgb, var(${red ? '--down' : '--up'}) ${Math.round(a * 100)}%, transparent)` : ''}">${v ? short(Math.abs(v)) : ''}</button></td>`;
      }).join('') + '</tr>';
    }
    return `<div class="card" id="calcard"><div class="card-head"><b>Money-in calendar</b>
      <div class="ranges" id="calmode">${[['buy', 'Bought'], ['sell', 'Sold'], ['net', 'Net in']].map(([k, l]) => `<button type="button" data-m="${k}" class="${k === mode ? 'on' : ''}">${l}</button>`).join('')}</div></div>
      <div class="pad"><table class="calgrid"><thead><tr><th></th>${MONTHS.map((x) => `<th>${x}</th>`).join('')}</tr></thead><tbody>${rows}</tbody></table>
      <small class="muted">Darker = more money. Click a month to see its orders. Shares that came without a trade are left out.</small><div id="calorders"></div></div></div>`;
  };
  const bindCalendar = (root) => {
    const showMonth = (k) => {
      const list = [];
      P.DATA.holdings.forEach((h) => h.orders.filter((o) => !o.outside && o.date.startsWith(k)).forEach((o) => list.push([h, o])));
      list.sort((a, b) => a[1].date.localeCompare(b[1].date));
      const [y, mo] = k.split('-');
      $('#calorders', root).innerHTML = `<div class="calorders"><b>${fmtMonth(y, +mo - 1)}</b> · ${P.plural(list.length, 'order')}` + (list.length ? `<table class="tbl">${list.map(([h, o]) =>
        `<tr data-href="${esc(P.href.holding(h))}"><td>${P.date(o.date)}</td><td><b>${esc(h.symbol)}</b></td><td><span class="pill ${o.type.toLowerCase()}">${o.type}</span></td><td class="num">${P.qty(o.qty)}</td><td class="num">${inr(o.price)}</td><td class="num">${inr(o.qty * o.price, 0)}</td></tr>`).join('')}</table>` : '<div class="muted">No orders.</div>') + '</div>';
    };
    root.querySelectorAll('.cal').forEach((b) => { b.onclick = () => { root.querySelectorAll('.cal').forEach((x) => x.classList.toggle('sel', x === b)); showMonth(b.dataset.k); }; });
    $('#calmode', root).onclick = (e) => {
      const b = e.target.closest('button');
      if (!b) return;
      store.set('calMode', b.dataset.m);
      root.outerHTML = calendar();
      bindCalendar($('#calcard'));
    };
  };

  // ---------- gold bond timeline ----------
  const MON = { JAN: 0, FEB: 1, MR: 2, MAR: 2, APR: 3, MAY: 4, JUN: 5, JUL: 6, AUG: 7, SEP: 8, OC: 9, OCT: 9, NOV: 10, DEC: 11 };
  const sgbRows = (hs) => hs.filter((h) => /^SGB/.test(h.symbol) && h.qty > 0).map((h) => {
    const m = h.symbol.match(/^SGB([A-Z]+?)(\d{2})([IVX]*)$/);
    if (!m || !(m[1] in MON)) return null;
    const mm = MON[m[1]], yy = 2000 + +m[2], now = new Date(), nowIdx = now.getFullYear() * 12 + now.getMonth();
    const startIdx = Math.min(...h.orders.map((o) => +o.date.slice(0, 4) * 12 + +o.date.slice(5, 7) - 1));
    const issueIdx = (yy - 8) * 12 + mm;  // issued 8 years before it matures
    const half = h.qty * h.avg * 0.025 / 2;
    let paid = 0, next = null;
    for (let i = issueIdx + 6; i <= yy * 12 + mm; i += 6) {
      if (i > nowIdx) { next = next ?? i; continue; }
      if (i > startIdx) paid++;
    }
    return { h, series: m[3] || '—', mat: yy * 12 + mm, matDate: `${yy}-${String(mm + 1).padStart(2, '0')}-01`, half, paid, received: paid * half, next };
  }).filter(Boolean).sort((a, b) => a.mat - b.mat);
  const fmtIdx = (i) => fmtMonth(Math.floor(i / 12), i % 12);
  const goldCard = (hs) => {
    const rows = sgbRows(hs);
    if (!rows.length) return '';
    const total = rows.reduce((a, r) => a + r.received, 0);
    const nextAll = rows.filter((r) => r.next != null).sort((a, b) => a.next - b.next)[0];
    return `<div class="card" id="goldcard"><div class="card-head"><b>Gold bond timeline</b><span class="muted">each dot is a bond, placed at its maturity month</span></div>
      <div class="chart" id="goldchart" style="height:300px"></div>
      <div class="pad"><div class="legend"><span>Interest received so far: <b class="up">${inr(total, 0)}</b></span>${nextAll ? `<span>Next payment: <b>${fmtIdx(nextAll.next)}</b> (${esc(nextAll.h.symbol)})</span>` : ''}<span class="tag">estimated</span></div>
      <small class="muted">Gold bonds pay 2.5% a year on the issue price, every six months, for 8 years. The issue price is not in your files, so your average buy price is used and the issue month is worked out as maturity minus 8 years.</small></div>
      <div class="tblwrap"><table class="tbl"><thead><tr><th>Bond</th><th>Series</th><th class="num">Units</th><th>Matures</th><th class="num">Each payment</th><th class="num">Received so far</th><th>Next payment</th></tr></thead><tbody>${rows.map((r) =>
        `<tr data-href="${esc(P.href.holding(r.h))}"><td><b>${esc(r.h.symbol)}</b></td><td>${r.series}</td><td class="num">${P.qty(r.h.qty)}</td><td data-v="${r.mat}">${fmtIdx(r.mat)}</td><td class="num">${inr(r.half, 0)}</td><td class="num">${inr(r.received, 0)}</td><td>${r.next != null ? fmtIdx(r.next) : 'matured'}</td></tr>`).join('')}</tbody></table></div></div>`;
  };
  const drawGold = (hs) => {
    const rows = sgbRows(hs), el = $('#goldchart');
    const c = el && P.newChart(el);
    if (!c) return;
    const today = new Date().toISOString().slice(0, 10);
    c.setOption({
      animation: false, grid: { left: 30, right: 60, top: 20, bottom: 30 },
      tooltip: { backgroundColor: P.css('--card'), borderColor: P.css('--line'), textStyle: { color: P.css('--text'), fontSize: 12 }, formatter: (p) => {
        const r = rows[p.dataIndex];
        return `<b>${esc(r.h.symbol)}</b> (series ${r.series})<br/>${P.qty(r.h.qty)} units · matures ${fmtIdx(r.mat)}<br/>Each payment ≈ ${inr(r.half, 0)} (estimated)<br/>Received so far ≈ ${inr(r.received, 0)}<br/>Next payment: ${r.next != null ? fmtIdx(r.next) : 'matured'}`;
      } },
      xAxis: { type: 'time', min: Date.parse(rows[0].matDate) - 6 * 30 * 864e5, max: Date.parse(rows[rows.length - 1].matDate) + 8 * 30 * 864e5, axisLabel: { color: P.css('--muted') }, axisLine: { lineStyle: { color: P.css('--line') } }, splitLine: { show: false } },
      yAxis: { type: 'value', min: 0, max: 7, show: false },
      series: [{ type: 'scatter', symbolSize: (v, p) => 12 + 6 * Math.sqrt(rows[p.dataIndex].h.qty), cursor: 'pointer',
        data: rows.map((r, i) => ({ value: [r.matDate, 1 + (i % 6)], itemStyle: { color: P.css('--accent'), opacity: 0.85 } })),
        labelLayout: { moveOverlap: 'shiftY' }, label: { show: true, position: 'right', distance: 6, color: P.css('--text'), fontSize: 11, formatter: (p) => `${rows[p.dataIndex].h.symbol.replace('SGB', '')} · ${P.qty(rows[p.dataIndex].h.qty)}u` },
        markLine: { symbol: 'none', silent: true, label: { formatter: 'today', color: P.css('--muted') }, lineStyle: { color: P.css('--muted'), type: 'dashed' }, data: [{ xAxis: today }] } }],
    });
    c.on('click', (p) => (location.hash = P.href.holding(rows[p.dataIndex].h)));
  };

  // ---------- put the cards on the pages after each draw ----------
  const enhance = () => {
    const page = $('#page');
    if (!page || page.dataset.x === location.hash || !P.DATA) return;
    page.dataset.x = location.hash;
    const r = route();
    if (r[0] === '' || r[0] === undefined) {
      const first = page.querySelector('.card');
      if (first) {
        const series = P.series(P.DATA.holdings), idx = portfolioIndex(series), dd = ddSeries(idx);
        const worst = dd.length ? Math.min(...dd.map((x) => x[1])) : 0, now = dd.length ? dd[dd.length - 1][1] : 0;
        first.insertAdjacentHTML('afterend', card('Portfolio fall from the top', `now ${pct(now).replace('+', '')} · worst ${pct(worst).replace('+', '')} (estimated: money you added is taken out)`, '<div class="chart short" id="ddchart"></div>') + calendar());
        ddChart($('#ddchart'), dd, 'Estimated: money you added or took out is not counted as a gain or loss');
        if ($('#calcard')) bindCalendar($('#calcard'));
      }
    } else if (r[0] === 'holdings' && r[1] && r[1] !== 'all') {
      const h = P.find(r[1]);
      const priceCard = $('#c1') && $('#c1').closest('.card');
      if (h && priceCard && h.prices.length > 1) {
        const dd = ddSeries(h.prices), now = dd[dd.length - 1][1];
        priceCard.insertAdjacentHTML('afterend', card('Fall from the top', `now ${pct(now).replace('+', '')} below the best close · worst ${pct(Math.min(...dd.map((x) => x[1]))).replace('+', '')}`, '<div class="chart short" id="ddchart"></div>'));
        ddChart($('#ddchart'), dd);
      }
    } else if ((r[0] === 'holdings' && r[1] === 'all') || r[0] === 'categories') {
      let hs = P.DATA.holdings;
      if (r[0] === 'categories') hs = r[1] && r[1] !== 'all' && P.catList().includes(r[1]) ? P.cat(r[1]).all : [];
      const html = goldCard(hs);
      const before = [...page.querySelectorAll('.card')].find((c) => /What you hold|Holdings in/.test(c.textContent.slice(0, 60)));
      if (html && before) { before.insertAdjacentHTML('beforebegin', html); drawGold(hs); }
    }
  };
  new MutationObserver(() => enhance()).observe(document.body, { childList: true, subtree: true });

  // ---------- jump anywhere ----------
  let jump = null;
  const jumpItems = (q) => {
    q = q.trim().toLowerCase();
    const items = [];
    [['Home', '#/'], ['Holdings', '#/holdings'], ['All holdings', '#/holdings/all'], ['Categories', '#/categories'], ['Sync', '#/sync']]
      .forEach(([t, h]) => items.push({ kind: 'Page', t, h, hay: t.toLowerCase(), rank: 2 }));
    P.catList().forEach((c) => items.push({ kind: 'Category', t: c, h: P.href.cat(c), hay: c.toLowerCase(), rank: 1 }));
    P.DATA.holdings.forEach((x) => items.push({ kind: x.qty > 0 ? 'Holding' : 'Sold', t: x.symbol, sub: x.name !== x.symbol ? x.name : '', old: x.symbols.filter((s) => s !== x.symbol),
      h: P.href.holding(x), hay: (x.symbol + ' ' + x.name + ' ' + x.symbols.join(' ')).toLowerCase(), rank: x.qty > 0 ? 0 : 3 }));
    const hit = items.filter((i) => !q || i.hay.includes(q));
    hit.sort((a, b) => a.rank - b.rank || (b.hay.startsWith(q) - a.hay.startsWith(q)) || a.t.localeCompare(b.t));
    return hit.slice(0, 40);
  };
  const closeJump = () => { if (jump) { jump.remove(); jump = null; } };
  const openJump = () => {
    if (jump || !P.DATA) return;
    jump = document.createElement('div');
    jump.className = 'jump';
    jump.innerHTML = '<div class="jump-box" role="dialog" aria-label="Jump to"><input id="jq" placeholder="Jump to a holding, category or page…" autocomplete="off" /><div class="jump-list" id="jl"></div><small class="muted">↑ ↓ to move · Enter to open · Esc to close</small></div>';
    document.body.appendChild(jump);
    let at = 0, items = [];
    const draw = () => {
      items = jumpItems($('#jq').value);
      at = Math.min(at, Math.max(items.length - 1, 0));
      $('#jl').innerHTML = items.map((i, n) => `<a href="${esc(i.h)}" class="ji ${n === at ? 'on' : ''} ${i.kind === 'Sold' ? 'sold' : ''}" data-n="${n}"><b>${esc(i.t)}</b>${i.sub ? ` <span class="muted">${esc(i.sub)}</span>` : ''}${i.old && i.old.length ? ` <small class="muted">was ${i.old.map(esc).join(', ')}</small>` : ''}<small class="kind">${i.kind}</small></a>`).join('') || '<div class="muted pad">Nothing found.</div>';
      const on = $('#jl .on');
      if (on) on.scrollIntoView({ block: 'nearest' });
    };
    $('#jq').oninput = () => { at = 0; draw(); };
    $('#jq').onkeydown = (e) => {
      if (e.key === 'ArrowDown') { at = Math.min(at + 1, items.length - 1); draw(); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { at = Math.max(at - 1, 0); draw(); e.preventDefault(); }
      else if (e.key === 'Enter' && items[at]) { location.hash = items[at].h; closeJump(); }
      else if (e.key === 'Escape') closeJump();
    };
    jump.onclick = (e) => { if (e.target === jump || e.target.closest('.ji')) closeJump(); };
    draw();
    $('#jq').focus();
  };
  P.openJump = openJump;
  document.addEventListener('keydown', (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement && document.activeElement.tagName) || (document.activeElement && document.activeElement.isContentEditable);
    if ((e.key === 'k' || e.key === 'K') && (e.metaKey || e.ctrlKey)) { e.preventDefault(); jump ? closeJump() : openJump(); return; }
    if (e.key === 'Escape' && jump) { closeJump(); return; }
    if (typing || jump || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === '/') { e.preventDefault(); openJump(); return; }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {  // move through the left list
      const items = [...document.querySelectorAll('#list a.li')].filter((a) => !a.hidden);
      if (!items.length) return;
      const now = items.findIndex((a) => a.classList.contains('on'));
      const next = items[Math.max(0, Math.min(items.length - 1, now + (e.key === 'ArrowDown' ? 1 : -1)))];
      if (next && next !== items[now]) { e.preventDefault(); location.hash = next.getAttribute('href'); }
    }
  });

  // ---------- pick which columns a table shows ----------
  const colKey = (tb) => 'cols:' + [...tb.tHead.rows[0].cells].map((c) => c.dataset.label || c.textContent.trim()).join('|');
  const applyCols = (tb) => {
    const hide = store.get(colKey(tb), []);
    tb.querySelectorAll('tr').forEach((tr) => {
      if (tr.querySelector('td[colspan]')) return;
      [...tr.cells].forEach((c, i) => { c.style.display = hide.includes(i) ? 'none' : ''; });
    });
  };
  const pickers = () => document.querySelectorAll('.page table.tbl:not(.orders)').forEach((tb) => {
    if (tb.dataset.picker || !tb.tHead || tb.tHead.rows[0].cells.length < 5) return;
    const head = tb.closest('.card') && tb.closest('.card').querySelector('.card-head');
    if (!head || !tb.dataset.sortable) return;
    tb.dataset.picker = '1';
    const btn = document.createElement('button');
    btn.type = 'button'; btn.className = 'btn small colbtn'; btn.textContent = 'Columns';
    head.appendChild(btn);
    applyCols(tb);
    btn.onclick = (e) => {
      e.stopPropagation();
      document.querySelectorAll('.colpop').forEach((p) => p.remove());
      const hide = store.get(colKey(tb), []);
      const pop = document.createElement('div');
      pop.className = 'colpop';
      pop.innerHTML = [...tb.tHead.rows[0].cells].map((c, i) => i === 0 ? '' : `<label><input type="checkbox" data-i="${i}" ${hide.includes(i) ? '' : 'checked'} /> ${esc(c.dataset.label || c.textContent.trim())}</label>`).join('');
      head.style.position = 'relative';
      head.appendChild(pop);
      pop.onclick = (ev) => ev.stopPropagation();
      pop.onchange = () => {
        store.set(colKey(tb), [...pop.querySelectorAll('input')].filter((x) => !x.checked).map((x) => +x.dataset.i));
        applyCols(tb);
      };
    };
  });
  document.addEventListener('click', () => document.querySelectorAll('.colpop').forEach((p) => p.remove()));
  new MutationObserver(() => pickers()).observe(document.body, { childList: true, subtree: true });

  // ---------- swipe between holdings on a phone ----------
  const holdingOrder = () => {
    const out = [];
    P.catList().forEach((c) => P.held().filter((x) => P.catOf(x) === c).sort((a, b) => b.current - a.current).forEach((x) => out.push(x)));
    P.sold().sort((a, b) => ((b.orders.length ? b.orders[b.orders.length - 1].date : '')).localeCompare(a.orders.length ? a.orders[a.orders.length - 1].date : '')).forEach((x) => out.push(x));
    return out;
  };
  let t0 = null;
  document.addEventListener('touchstart', (e) => {
    const t = e.touches[0];
    t0 = e.target.closest && e.target.closest('.chart, .scroll, input, select, .colpop') ? null : { x: t.clientX, y: t.clientY };
  }, { passive: true });
  document.addEventListener('touchend', (e) => {
    if (!t0 || window.innerWidth > 900) return;
    const r = route();
    if (r[0] !== 'holdings' || !r[1] || r[1] === 'all') return;
    const t = e.changedTouches[0], dx = t.clientX - t0.x, dy = t.clientY - t0.y;
    t0 = null;
    if (Math.abs(dx) < 70 || Math.abs(dy) > 50) return;
    const order = holdingOrder(), i = order.findIndex((x) => x === P.find(r[1]));
    const to = order[i + (dx < 0 ? 1 : -1)];
    if (i >= 0 && to) location.hash = P.href.holding(to);
  }, { passive: true });
})();
