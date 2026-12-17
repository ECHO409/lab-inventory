(() => {
  const {user, lab} = document.currentScript.dataset;
  const prefix = 'nprdc-' + user + '-';
  const get = (key, fallback) => {
    try { return JSON.parse(localStorage.getItem(prefix+key)) ?? fallback; }
    catch { return fallback; }
  };
  function save(key, data) {
    try { localStorage.setItem(prefix+key, JSON.stringify(data)); }
    catch { alert('Browser storage unavailable. This preference will not persist.'); }
  }
  function button(label, action) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'btn btn-secondary workspace-tool';
    b.textContent = label;
    b.onclick = action;
    return b;
  }
  const root = document.documentElement;
  const workspace = document.querySelector('#workspace');
  document.querySelector('#select-page')?.addEventListener('change',e=>{
    document.querySelectorAll('input[form=bulk]').forEach(field=>field.checked=e.target.checked);
  });
  const tools = document.createElement('div');
  tools.className = 'ops-tools';
  workspace.before(tools);
  root.dataset.theme = get('appearance','light');
  const theme = document.querySelector('#appearance');
  if (theme) {
    theme.value = root.dataset.theme;
    theme.onchange = () => {
      root.dataset.theme = theme.value;
      save('appearance',theme.value);
    };
  }
  const app = document.querySelector('.app');
  app.classList.toggle('compact-nav',get('compact',false));
  const collapse = button('☰', () => save('compact',app.classList.toggle('compact-nav')));
  collapse.title = 'Toggle sidebar';
  collapse.setAttribute('aria-label',collapse.title);
  collapse.classList.add('collapse-nav');
  document.querySelector('.topbar').prepend(collapse);
  const address = location.pathname + location.search;
  const key = 'pins-'+lab;
  const pinned = get(key,[]);
  const pins = document.querySelector('#pins');
  if (pins) {
    if (!pinned.length) pins.textContent = 'No saved links yet.';
    pinned.forEach(({href,label}) => {
      if (new URL(href,location.origin).origin !== location.origin) return;
      const a = document.createElement('a');
      a.className = 'link';
      a.href = href;
      a.textContent = label;
      const row = document.createElement('p');
      row.append(a,button('Remove',()=>{
        save(key,get(key,[]).filter(p=>p.href!==href));
        row.remove();
      }));
      pins.append(row);
    });
  } else if (!document.querySelector('input[type=password]') && !location.search.includes('token=')) {
    const label = () => pinned.some(p=>p.href===address) ? '★ Saved' : '☆ Save view';
    const star = button(label(),()=>{
      const i = pinned.findIndex(p=>p.href===address);
      if (i>=0) pinned.splice(i,1);
      else pinned.push({href:address,label:document.title+' '+location.search});
      save(key,pinned);
      star.textContent = label();
    });
    tools.append(star);
  }
  let hidden = get('widgets',[]);
  workspace.querySelectorAll('[data-widget],.dashboard-kpis-primary .kpi,.dashboard-kpis-secondary .kpi,.store-metric').forEach(card=>{
    const name = card.dataset.widget || card.querySelector('.kpi-label, span')?.textContent.trim();
    if (!name) return;
    card.hidden = hidden.includes(name);
    const hide = button('×',e=>{
      e.preventDefault();
      hidden.push(name);
      save('widgets',hidden);
      card.hidden = true;
    });
    hide.title = 'Hide '+name+' · restore in My workspace';
    hide.setAttribute('aria-label',hide.title);
    hide.classList.add('widget-hide');
    card.classList.add('widget');
    card.append(hide);
  });
  document.querySelector('#show-widgets')?.addEventListener('click', e=>{
    save('widgets',[]);
    e.target.textContent='All widgets restored';
  });
  if (workspace.querySelector('table')) {
    const expand = button('Expand view',()=>{
      expand.textContent = app.classList.toggle('expanded') ? 'Exit expanded view' : 'Expand view';
    });
    tools.append(expand);
    document.addEventListener('keydown', e=>{
      if (e.key === 'Escape' && app.classList.contains('expanded')) expand.click();
    });
  }
  const search = document.querySelector('.topbar-search input');
  document.addEventListener('keydown',e=>{
    if (e.target.matches('input,select,textarea,[contenteditable]')) return;
    if (e.key==='/' && search) { e.preventDefault(); search.focus(); }
    if (e.altKey && e.key.toLowerCase()==='n') document.querySelector('.ops-bell')?.click();
  });
  const banner = document.querySelector('#connectivity');
  function connectivity(){banner.hidden = navigator.onLine;}
  connectivity();
  ['online','offline'].forEach(evt=>window.addEventListener(evt,connectivity));
  document.addEventListener('submit',e=>{
    if (e.defaultPrevented) return;
    if (e.target.id === 'bulk' && e.target.elements.action.value === 'export') return;
    if (!navigator.onLine || e.target.dataset.busy) { e.preventDefault(); connectivity(); return; }
    if (e.target.method !== 'post' || e.target.target === '_blank') return;
    e.target.dataset.busy='1';
    e.target.setAttribute('aria-busy','true');
    setTimeout(()=>reset(e.target),15000);
  });
  function reset(f){ delete f.dataset.busy; f.removeAttribute('aria-busy'); }
  window.addEventListener('pageshow',()=>document.querySelectorAll('form[data-busy]').forEach(reset));
  document.querySelectorAll('[data-expected]').forEach(field=>{
    field.oninput = ()=>{
      const row=field.closest('tr');
      const difference=Number((field.valueAsNumber-Number(field.dataset.expected)).toFixed(6));
      row.querySelector('output').value = field.value ? difference : '';
      row.querySelector('[name^=reason]').required = Boolean(difference);
    };
  });
  const selector = document.querySelector('#catalog_item_id');
  document.querySelector('#purchase_order_id')?.addEventListener('change', e=>{
    const option=e.target.selectedOptions[0];
    if (!option.dataset.item) return;
    selector.value=option.dataset.item;
    selector.dispatchEvent(new Event('change'));
    document.querySelector('#supplier').value=option.dataset.supplier;
  });
  const count = document.querySelector('#count-scan');
  function focusLot(raw) {
    const hits = Array.from(document.querySelectorAll('[data-lot]')).filter(field=>
      field.dataset.lot===raw || field.dataset.barcode===raw);
    document.querySelector('#scan-note').textContent=hits.length===1 ? 'Check the lot before entering the physical quantity.' :
      hits.length ? 'Multiple lots match. Select the correct row manually.' : 'No matching lot in this count.';
    if (hits.length===1) hits[0].focus();
  }
  count?.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();focusLot(count.value.trim());}});
  const target = count || document.querySelector('#workspace input[name=q]') || search;
  if (!target || document.querySelector('#stockCodeScanner')) return;
  const camera = button('Scan code',async()=>{
    if (!('BarcodeDetector' in window) || !navigator.mediaDevices?.getUserMedia) {
      target.focus();
      alert('Camera scanning needs HTTPS and a supported browser. Use a USB scanner or type the code in search.');
      return;
    }
    const panel=document.createElement('dialog');
    const video=document.createElement('video');
    video.playsInline=true;
    panel.append(video,button('Close',()=>panel.close()));
    document.body.append(panel);
    panel.showModal();
    const close=()=>{video.srcObject?.getTracks().forEach(t=>t.stop()); panel.remove();};
    panel.onclose=close;
    window.addEventListener('pagehide',close,{once:true});
    try {
      const detector=new BarcodeDetector();
      video.srcObject=await navigator.mediaDevices.getUserMedia({video:{facingMode:'environment'}});
      if (!panel.open) return close();
      await video.play();
      while(panel.open) {
        const [code]=await detector.detect(video);
        if (!panel.open) break;
        if (code?.rawValue) {
          panel.close();
          if (count) {
            count.value=code.rawValue;
            focusLot(code.rawValue);
          } else if (selector && location.pathname.endsWith('/issue')) {
            const response=await fetch(selector.dataset.lookup+'?code='+encodeURIComponent(code.rawValue));
            const item=await response.json();
            if (!item.found) return alert('No matching catalog item.');
            selector.value=String(item.id);
            selector.dispatchEvent(new Event('change'));
          } else {
            target.value=code.rawValue;
            target.form.requestSubmit();
          }
          break;
        }
        await new Promise(resolve=>setTimeout(resolve,200));
      }
    } catch {
      panel.close();
      close();
      alert('Scan unavailable. Check camera permission or enter the code manually.');
    }
  });
  tools.append(camera);
})();
