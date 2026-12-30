/** Одна карточка рейтинга для 5БУКВ и КВОРДЛИ. Данные уже пришли с таблицей. */
(() => {
    'use strict';

    const card = document.createElement('aside');
    card.id = 'rating-card';
    card.className = 'definition-popover rating-card';
    card.hidden = true;
    card.setAttribute('aria-labelledby', 'rating-card-title');
    document.body.append(card);

    const decimal = new Intl.NumberFormat('ru-RU', {
        minimumFractionDigits: 1, maximumFractionDigits: 1,
    });
    let anchor = null;
    let pinned = false;
    let timer;

    function element(tag, text) {
        const node = document.createElement(tag);
        node.textContent = text;
        return node;
    }

    function render({name, played, score, details}) {
        const {wins, average, best_streak: best, points, bonus} = details;
        const title = element('h2', name);
        title.id = 'rating-card-title';
        title.className = 'definition-title';
        const stats = document.createElement('dl');
        for (const [label, value] of [
            ['Игр в зачёте', played],
            ['Доля побед', Math.round(100 * wins / played) + '%'],
            ['Попыток на победу', decimal.format(average)],
            ['Лучшая серия', best],
            ['Рейтинг', score],
        ]) {
            const row = document.createElement('div');
            row.append(element('dt', label), element('dd', value));
            stats.append(row);
        }
        const formula = document.createElement('div');
        formula.className = 'rating-equation';
        formula.append(
            element('div', points), element('span', '+'), element('div', bonus),
            element('span', '='), element('strong', score),
            element('small', 'за партии'), element('small', 'за серию'), element('small', 'итого'),
        );
        card.replaceChildren(title, stats, formula);
    }

    function close() {
        clearTimeout(timer);
        anchor?.setAttribute('aria-expanded', 'false');
        anchor = null;
        pinned = false;
        card.hidden = true;
    }

    function position() {
        if (!anchor) return;
        const rect = anchor.getBoundingClientRect();
        const width = document.documentElement.clientWidth;
        const height = window.innerHeight;
        if (!rect.width || rect.bottom < 0 || rect.top > height) return close();
        const below = height - rect.bottom - 24;
        const above = rect.top - 24;
        card.style.maxHeight = Math.max(below, above) + 'px';
        const top = card.offsetHeight <= below ? rect.bottom + 10 : rect.top - card.offsetHeight - 10;
        card.style.top = top + 'px';
        card.style.left = Math.max(14, Math.min(rect.left - 18, width - card.offsetWidth - 14)) + 'px';
    }

    function open(button, item, pin) {
        if (!button.isConnected || !button.getClientRects().length) return;
        close();
        anchor = button;
        pinned = pin;
        button.setAttribute('aria-expanded', 'true');
        render(item);
        card.hidden = false;
        card.scrollTop = 0;
        position();
    }

    function leave(event) {
        if (event.pointerType !== 'mouse') return;
        clearTimeout(timer);
        if (!pinned) timer = setTimeout(close, 200);
    }

    function attach(label, item) {
        // При обновлении API старый ответ не должен ломать всю таблицу.
        const data = item.details;
        if (!data || !item.played || !Number.isFinite(data.average)
            || !Number.isInteger(data.wins) || !Number.isInteger(data.best_streak)
            || data.points + data.bonus !== item.score) return;
        const button = element('button', label.textContent);
        button.type = 'button';
        button.className = 'rating-trigger';
        button.setAttribute('aria-label', item.name);
        button.setAttribute('aria-controls', card.id);
        button.setAttribute('aria-expanded', 'false');
        button.addEventListener('click', () => {
            if (anchor === button && pinned) close();
            else open(button, item, true);
        });
        button.addEventListener('pointerenter', event => {
            if (event.pointerType !== 'mouse') return;
            clearTimeout(timer);
            if (anchor !== button) timer = setTimeout(() => open(button, item, false), 160);
        });
        button.addEventListener('pointerleave', leave);
        label.replaceChildren(button);
    }

    card.addEventListener('pointerenter', () => clearTimeout(timer));
    card.addEventListener('pointerleave', leave);
    function closeOutside(event) {
        if (anchor && !anchor.contains(event.target) && !card.contains(event.target)) close();
    }
    document.addEventListener('click', closeOutside, true);
    document.addEventListener('focusin', closeOutside);
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || !anchor) return;
        event.preventDefault();
        event.stopPropagation();
        close();
    }, true);
    window.addEventListener('resize', position);
    window.addEventListener('scroll', position, {passive: true});
    window.addEventListener('pagehide', close);
    window.RatingCard = {attach, close};
})();
