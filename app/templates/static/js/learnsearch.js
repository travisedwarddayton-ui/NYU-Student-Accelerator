/* Learn-search autocomplete.
 * Auto-wires every "What do you want to learn?" box (top nav on courses/course/
 * paper pages). Suggests the student's own concept/topics; selecting one hands off
 * to the Coach (/coach?topic=...) for grounded interaction. Free text + Enter goes
 * to the Coach as a question (/coach?ask=...). Self-contained: injects its own CSS.
 */
(function(){
  const inputs = document.querySelectorAll('input[placeholder="What do you want to learn?"]');
  if(!inputs.length) return;
  const esc = s => (s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

  const css = `
  .learn-ac{position:absolute;top:calc(100% + 6px);left:0;right:0;z-index:200;background:#fff;
    border:1px solid #E2E2E2;border-radius:10px;box-shadow:0 12px 30px rgba(0,0,0,.15);
    padding:5px;max-height:340px;overflow:auto;min-width:250px}
  .learn-cap{font-size:10px;letter-spacing:.5px;text-transform:uppercase;color:#9A9A9A;padding:5px 11px 3px}
  .learn-item{display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;
    background:none;border:none;text-align:left;font:inherit;font-size:13.5px;color:#1B1B1B;
    padding:8px 11px;border-radius:7px;cursor:pointer}
  .learn-item:hover,.learn-item.on{background:#F3F1FF;color:#3B29FF}
  .learn-name{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .learn-meta{font-size:11px;color:#9A9A9A;flex-shrink:0}
  .learn-item:hover .learn-meta,.learn-item.on .learn-meta{color:#7A73C8}
  .learn-empty{padding:10px 12px;font-size:12.5px;color:#9A9A9A}`;
  const st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);

  inputs.forEach(setup);

  function setup(input){
    input.setAttribute('autocomplete','off');
    const wrap = input.closest('label, .search') || input.parentElement;
    if(getComputedStyle(wrap).position === 'static') wrap.style.position = 'relative';
    const ac = document.createElement('div'); ac.className = 'learn-ac'; ac.hidden = true;
    wrap.appendChild(ac);

    let items = [], active = -1, timer = null, lastQ = null;
    const go     = topic => { location.href = '/coach?topic=' + encodeURIComponent(topic); };
    const goFree = text  => { location.href = '/coach?ask='   + encodeURIComponent(text);  };
    const hide   = () => { ac.hidden = true; active = -1; };

    function render(){
      if(!items.length){
        ac.innerHTML = '<div class="learn-empty">No matching topics — press Enter to ask the Coach anyway</div>';
        ac.hidden = false; return;
      }
      ac.innerHTML = '<div class="learn-cap">Topics from your courses</div>' + items.map((t,i)=>
        `<button type="button" class="learn-item${i===active?' on':''}" data-i="${i}">`
        + `<span class="learn-name">${esc(t.name)}</span>`
        + (t.courses ? `<span class="learn-meta">${t.courses} course${t.courses>1?'s':''}</span>` : '')
        + '</button>').join('');
      ac.hidden = false;
    }
    async function fetchTopics(q){
      try{
        const r = await fetch('/api/coach/topics?limit=8&q=' + encodeURIComponent(q), {credentials:'same-origin'});
        const d = await r.json();
        items = d.topics || []; active = -1; render();
      }catch(_){ items = []; hide(); }
    }
    input.addEventListener('input', ()=>{
      const q = input.value.trim();
      clearTimeout(timer);
      timer = setTimeout(()=>{ if(q === lastQ) return; lastQ = q; fetchTopics(q); }, 140);
    });
    input.addEventListener('focus', ()=>{ lastQ = input.value.trim(); fetchTopics(lastQ); });
    input.addEventListener('keydown', e=>{
      if(ac.hidden){ if(e.key === 'Enter' && input.value.trim()) goFree(input.value.trim()); return; }
      if(e.key === 'ArrowDown'){ e.preventDefault(); active = Math.min(active + 1, items.length - 1); render(); }
      else if(e.key === 'ArrowUp'){ e.preventDefault(); active = Math.max(active - 1, 0); render(); }
      else if(e.key === 'Enter'){ e.preventDefault();
        if(active >= 0 && items[active]) go(items[active].name);
        else if(input.value.trim()) goFree(input.value.trim());
      }
      else if(e.key === 'Escape'){ hide(); }
    });
    ac.addEventListener('mousedown', e=>{                 // mousedown beats input blur
      const b = e.target.closest('.learn-item'); if(!b) return;
      e.preventDefault(); const t = items[+b.dataset.i]; if(t) go(t.name);
    });
    document.addEventListener('click', e=>{ if(!wrap.contains(e.target)) hide(); });
  }
})();
