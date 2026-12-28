// Both query forms replace the answer and its sources after each request.
const submissions = new WeakMap();

document.addEventListener('htmx:beforeRequest', (event) => {
    const { elt, xhr } = event.detail;
    if (elt.id !== 'ask-form') return;
    submissions.set(xhr, {
        question: document.getElementById('question').value.trim(),
        role: document.getElementById('role-label-hidden')?.value ||
            document.querySelector('#role option:checked')?.textContent || ''
    });
});

function showSubmittedQuestion(panel, submitted) {
    if (!submitted) return;
    const long = submitted.question.length > 200 || submitted.question.split('\n').length > 3;
    const origin = document.createElement(long ? 'details' : 'div');
    origin.className = 'submitted-query';
    const heading = document.createElement(long ? 'summary' : 'div');
    heading.className = 'submitted-heading';
    heading.textContent = panel.dataset.question;
    const role = document.createElement('bdi');
    role.className = 'submitted-role';
    role.textContent = submitted.role;
    role.title = panel.dataset.role;
    heading.append(role);
    const question = document.createElement('p');
    question.className = 'submitted-question';
    question.dir = 'auto';
    question.textContent = submitted.question;
    origin.append(heading, question);
    panel.prepend(origin);
}

// Keep the read-only HTML field used by API clients. In browsers without
// field-sizing, measure actual wrapping rather than imposing a height cap.
function fitAnswer(answer) {
    if (CSS.supports('field-sizing', 'content')) return;
    answer.style.height = '0px';
    answer.style.height = answer.scrollHeight + 'px';
}

function prepareCitations(panel, answer) {
    const context = panel.querySelector('#context-content');
    if (!context) return;
    // The translated heading already identifies the hint. Keep the protocol
    // marker in the HTTP response and leave all lines after the label intact.
    for (const hint of context.querySelectorAll('.source-hint > pre')) {
        hint.textContent = hint.textContent.replace(/^(\[[^\n]*) \| filename metadata\](?=\n|$)/, '$1]');
    }
    const passages = context.querySelectorAll('.source-passage > pre');
    for (const passage of passages) {
        // Only the first line is the supplied label. All delimiters and
        // apparent source labels within the excerpt are literal text.
        const text = passage.textContent;
        const split = text.indexOf('\n');
        if (split < 0) continue;
        const label = document.createElement('span');
        label.className = 'source-label';
        label.dir = 'auto';
        label.textContent = text.slice(0, split);
        passage.replaceChildren(label, text.slice(split));
    }

    const actions = document.createElement('div');
    actions.className = 'answer-actions';
    const makeCopyButton = (name, title) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = name;
        button.textContent = title;
        actions.append(button);
    };
    makeCopyButton('copy-answer', panel.dataset.copyAnswer);
    if (passages.length) {
        makeCopyButton('copy-with-sources', panel.dataset.copySources);
        const count = document.createElement('span');
        count.className = 'citation-count';
        count.textContent = panel.dataset.count + ' ' + passages.length;
        panel.querySelector('#context-panel > summary').append(count);
    }
    const status = document.createElement('span');
    status.setAttribute('role', 'status');
    actions.append(status);
    (answer.closest('.field') || answer).after(actions);
}

window.addEventListener('resize', () => {
    const answer = document.getElementById('answer');
    if (answer) fitAnswer(answer);
});

document.addEventListener('htmx:afterSwap', (event) => {
    const panel = event.detail.target;
    if (!panel.matches('.response-panel')) return;
    const answer = panel.querySelector('#answer');
    if (!answer) return;
    if (!answer.classList.contains('error')) {
        showSubmittedQuestion(panel, submissions.get(event.detail.xhr));
        answer.dir = 'auto';
        answer.rows = 1;
        fitAnswer(answer);
        prepareCitations(panel, answer);
        return;
    }

    // Keep the HTML response compatible with text clients, but give a failed
    // query its own persistent message, without an empty answer or citations.
    const notice = document.createElement('p');
    notice.className = 'query-error';
    notice.setAttribute('role', 'alert');
    notice.textContent = answer.value;
    panel.querySelector('#context-panel')?.remove();
    (answer.closest('.field') || answer).replaceWith(notice);
});

document.addEventListener('htmx:afterSettle', (event) => {
    const panel = event.detail.target;
    if (!panel.matches('.response-panel') || !panel.isConnected || panel.closest('[inert]')) return;
    if (document.activeElement !== document.body && document.activeElement.id !== 'ask-btn') return;
    panel.focus({ preventScroll: true });
    if (panel.getBoundingClientRect().top > window.innerHeight - 240) {
        panel.scrollIntoView({ block: 'start' });
    }
});

function selectText(node) {
    if (node instanceof HTMLTextAreaElement) {
        node.focus({ preventScroll: true });
        node.select();
    } else {
        const range = document.createRange();
        range.selectNodeContents(node);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
    }
}

document.addEventListener('click', async (event) => {
    const button = event.target.closest('.answer-actions button, .source-passage .copy-source');
    if (!button) return;
    const panel = button.closest('.response-panel');
    const context = panel.querySelector('#context-content');
    const answer = panel.querySelector('#answer');
    const passage = button.closest('.source-passage')?.querySelector('pre');
    const combined = button.classList.contains('copy-with-sources');
    const status = button.parentElement.querySelector('[role=status]');
    panel.querySelectorAll('[role=status]').forEach(item => { item.textContent = ''; });
    panel.querySelector('.manual-copy')?.remove();

    const parts = [passage ? passage.textContent : answer.value];
    if (combined) {
        for (const excerpt of context.querySelectorAll('.source-passage > pre')) parts.push(excerpt.textContent);
        const warning = context.querySelector(':scope > p.muted');
        if (warning) parts.push(warning.textContent);
    }
    const value = parts.join('\n\n');
    try {
        await navigator.clipboard.writeText(value);
        status.textContent = context.dataset.copied;
    } catch {
        // On an HTTP NAS, the clipboard API may be missing. Select exactly
        // the intended text, without button labels or filename-only hints.
        if (!button.isConnected) return;
        if (combined) {
            const selection = document.createElement('textarea');
            selection.readOnly = true;
            selection.dir = 'auto';
            selection.rows = 3;
            selection.className = 'manual-copy';
            selection.setAttribute('aria-label', button.textContent);
            selection.value = value;
            button.parentElement.after(selection);
            selectText(selection);
        } else {
            selectText(passage || answer);
        }
        status.textContent = context.dataset.manual;
    }
});
