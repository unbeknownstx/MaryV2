(function maryEverWork() {
  'use strict';

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text != null) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  async function run(bridge, action, data = {}) {
    const result = await bridge(`everwork.${action}`, [data]);
    if (!result?.ok) throw new Error(result?.error || 'Mary could not open EverWork.');
    return result;
  }

  function collectionSummary(result) {
    const skipped = result.skipped ? ` ${result.skipped} could not be saved.` : '';
    return `Found ${result.found} listings. Saved ${result.added} new. Already saved ${result.existing}.` + skipped;
  }

  function chatLocation(text) {
    const match = text.match(/^(?:mary,\s*)?(?:please\s+)?collect business listings (?:in|near)\s+([^!?\n]{2,100})[.!]?$/i);
    return match ? match[1].trim().replace(/\.$/, '') : '';
  }

  async function collectFromChat(bridge, location) {
    const result = await run(bridge, 'collect', {location, radius: 5, category: 'all'});
    return `${collectionSummary(result)} Open More → EverWork to review the businesses near ${location}.`;
  }

  function sourceLink(label, url) {
    try {
      const link = new URL(url);
      if (!['http:', 'https:'].includes(link.protocol) || link.username || link.password) return null;
      const a = node('a', label);
      a.href = link.href;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      return a;
    } catch {
      return null;
    }
  }

  function appendLine(card, values) {
    const text = values.filter(Boolean).join(' · ');
    if (text) card.append(node('p', text));
  }

  function renderRows(container, rows, empty, makeCard) {
    container.replaceChildren();
    if (!rows.length) {
      container.append(node('p', empty, 'ew-empty'));
      return;
    }
    let cursor = 0;
    const more = node('button', '', 'action');
    more.type = 'button';
    function next() {
      more.remove();
      for (const row of rows.slice(cursor, cursor + 20)) container.append(makeCard(row));
      cursor += 20;
      if (cursor < rows.length) {
        more.textContent = `Show more (${rows.length - cursor} left)`;
        container.append(more);
      }
    }
    more.addEventListener('click', next);
    next();
  }

  function prospectCard(lead) {
    const card = node('article', null, 'ew-record');
    card.append(node('h3', lead.name));
    appendLine(card, [lead.category, lead.address]);
    appendLine(card, [lead.phone, lead.email]);
    appendLine(card, [String(lead.status || 'saved').replace(/[-_]/g, ' ')]);
    const links = node('div', null, 'ew-links');
    const osm = sourceLink('OpenStreetMap', lead.sourceUrl);
    const website = lead.website && sourceLink('Business website', lead.website);
    if (osm) links.append(osm);
    if (website) links.append(website);
    card.append(links);
    return card;
  }

  const money = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'});

  function awardCard(award) {
    const card = node('article', null, 'ew-record');
    card.append(node('h3', award.vendor));
    appendLine(card, [money.format(award.amount), award.location, award.date]);
    appendLine(card, [award.title]);
    const source = sourceLink('View USAspending award', award.sourceUrl);
    if (source) card.append(source);
    return card;
  }

  function mount(target, bridge, getServer) {
    if (target.querySelector('.ew-board')) return;
    const board = node('div', null, 'ew-board');
    board.innerHTML = `
      <nav class="ew-nav" aria-label="EverWork views">
        <button type="button" data-view="prospects" aria-pressed="true">Prospects</button>
        <button type="button" data-view="awards" aria-pressed="false">Awards</button>
        <button type="button" data-view="quotes" aria-pressed="false">Quotes</button>
      </nav>
      <section data-pane="prospects">
        <form class="ew-form">
          <label>City or ZIP code<input name="location" required maxlength="100" placeholder="Lancaster, CA" autocomplete="off"></label>
          <div class="ew-pair">
            <label>Radius<select name="radius"><option value="5">5 miles</option><option value="10">10 miles</option><option value="25">25 miles</option><option value="50">50 miles</option></select></label>
            <label>Business type<select name="category"><option value="all">All types</option><option value="office">Offices</option><option value="retail">Retail</option><option value="industrial">Industrial</option><option value="healthcare">Healthcare</option><option value="education">Education</option><option value="hospitality">Hospitality</option></select></label>
          </div>
          <button type="submit" class="primary">Collect listings</button>
        </form>
        <p class="ew-status" role="status"></p>
        <div class="ew-heading"><h2>Saved prospects</h2><button type="button" data-reload class="action">Refresh</button></div>
        <div class="ew-results"></div>
        <small>Directory data © <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap contributors</a></small>
      </section>
      <section data-pane="awards" hidden>
        <form class="ew-form">
          <label>California city or county<input name="city" required maxlength="80" placeholder="Kern County" autocomplete="off"></label>
          <button type="submit" class="primary">Find janitorial awards</button>
        </form>
        <p class="ew-status" role="status">Look up past federal awards by place of performance.</p>
        <div class="ew-results"></div>
      </section>
      <section data-pane="quotes" hidden>
        <div class="ew-heading"><h2>Quote requests</h2><button type="button" class="action" data-reload>Refresh</button></div>
        <div class="ew-links" data-builder></div>
        <p class="ew-status" role="status"></p><div class="ew-results"></div>
      </section>`;
    target.replaceChildren(board);
    const pane = name => board.querySelector(`[data-pane="${name}"]`);
    const status = (panel, text) => { panel.querySelector('.ew-status').textContent = text; };
    const proposals = pane('quotes');
    let savedGeneration = 0;
    let quoteGeneration = 0;

    async function loadProspects() {
      const panel = pane('prospects');
      const generation = ++savedGeneration;
      try {
        const {leads} = await run(bridge, 'saved');
        if (savedGeneration !== generation) return;
        panel.querySelector('h2').textContent = `Saved prospects (${leads.length})`;
        renderRows(panel.querySelector('.ew-results'), leads, 'Your collected businesses will appear here.', prospectCard);
      } catch (error) {
        if (savedGeneration === generation) status(panel, error.message);
      }
    }

    function quoteCard(quote) {
      const card = node('article', null, 'ew-record');
      card.append(node('h3', quote.company || quote.city));
      appendLine(card, [quote.city, money.format(Number(quote.estimate)), quote.received?.slice(0, 10)]);
      const services = quote.services.map(item => String(item.id || '').replaceAll('-', ' ')).filter(Boolean);
      appendLine(card, services);
      appendLine(card, [quote.reference]);
      const button = node('button', 'Create follow-up task', 'action');
      button.type = 'button';
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          const result = await run(bridge, 'followup', {reference: quote.reference});
          button.textContent = 'Follow-up in Command Center';
          status(proposals, result.created ? 'Created a task in Mary’s Command Center.' : 'This quote already has a follow-up task.');
        } catch (error) {
          button.disabled = false;
          status(proposals, error.message);
        }
      });
      card.append(button);
      return card;
    }

    async function loadQuotes() {
      const generation = ++quoteGeneration;
      status(proposals, 'Loading quotes…');
      try {
        const result = await run(bridge, 'quotes');
        if (generation !== quoteGeneration) return;
        const container = proposals.querySelector('[data-builder]');
        container.replaceChildren();
        const address = new URL(getServer());
        if (address.origin === window.location.origin && ['localhost', '127.0.0.1'].includes(address.hostname)
            && Number.isInteger(result.quote_port) && result.quote_port >= 1 && result.quote_port <= 65535) {
          container.append(sourceLink('Open local quote builder', `http://${address.hostname}:${result.quote_port}/`));
        }
        status(proposals, `${result.quotes.length} quote ${result.quotes.length === 1 ? 'request' : 'requests'}.`);
        renderRows(proposals.querySelector('.ew-results'), result.quotes, 'Submit an estimate in the quote builder to see it here.', quoteCard);
      } catch (error) {
        if (generation === quoteGeneration) status(proposals, error.message);
      }
    }

    for (const button of board.querySelectorAll('[data-view]')) {
      button.addEventListener('click', () => {
        const name = button.dataset.view;
        for (const panel of board.querySelectorAll('[data-pane]')) panel.hidden = panel.dataset.pane !== name;
        for (const b of board.querySelectorAll('[data-view]')) b.setAttribute('aria-pressed', String(b === button));
        if (name === 'quotes') loadQuotes();
      });
    }

    const collect = pane('prospects').querySelector('form');
    collect.addEventListener('submit', async event => {
      event.preventDefault();
      const button = collect.querySelector('button');
      button.disabled = true;
      status(pane('prospects'), 'Looking up public listings…');
      try {
        const parameters = Object.fromEntries(new FormData(collect));
        parameters.radius = Number(parameters.radius);
        const result = await run(bridge, 'collect', parameters);
        status(pane('prospects'), collectionSummary(result));
      } catch (error) {
        status(pane('prospects'), error.message);
      } finally {
        button.disabled = false;
        await loadProspects();
      }
    });

    const awards = pane('awards');
    const search = awards.querySelector('form');
    search.addEventListener('submit', async event => {
      event.preventDefault();
      const button = search.querySelector('button');
      const results = awards.querySelector('.ew-results');
      results.replaceChildren();
      button.disabled = true;
      status(awards, 'Checking USAspending…');
      try {
        const result = await run(bridge, 'awards', Object.fromEntries(new FormData(search)));
        status(awards, `${result.awards.length} federal janitorial awards.`);
        renderRows(results, result.awards, 'No matching awards for this location.', awardCard);
      } catch (error) {
        status(awards, error.message);
      } finally {
        button.disabled = false;
      }
    });
    pane('prospects').querySelector('[data-reload]').addEventListener('click', loadProspects);
    proposals.querySelector('[data-reload]').addEventListener('click', loadQuotes);
    loadProspects();
  }

  window.MaryEverWork = {mount, chatLocation, collectFromChat};
})();
