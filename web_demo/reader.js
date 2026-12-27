/* Render the Markdown subset produced by MetricLens as DOM text and elements. */
(() => {
  "use strict";

  function inline(parent, text) {
    const tokens = /`([^`\n]*)`|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*/g;
    let offset = 0;
    for (const match of text.matchAll(tokens)) {
      parent.append(text.slice(offset, match.index));
      const [, code, strong, emphasis] = match;
      const element = document.createElement(code !== undefined ? "code" : strong !== undefined ? "strong" : "em");
      if (code !== undefined) element.textContent = code;
      else inline(element, strong ?? emphasis);
      parent.append(element);
      offset = match.index + match[0].length;
    }
    parent.append(text.slice(offset));
  }

  const heading = /^(#{1,6})\s+(.+)$/;
  const bullet = /^( *)([-+*]|\d+[.)])\s+(.+)$/;
  const divider = /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/;
  const quote = /^\s*>\s?/;
  const fence = /^\s*```/;

  function cells(line) {
    const text = line.trim().replace(/^\|/, "").replace(/\|$/, "");
    const values = [];
    let cell = "", code = false;
    for (let i = 0; i < text.length; i++) {
      const c = text[i];
      if (c === "\\" && text[i + 1] === "|") {
        cell += text[++i];
      } else if (c === "|" && !code) {
        values.push(cell.trim());
        cell = "";
      } else {
        if (c === "`") code = !code;
        cell += c;
      }
    }
    values.push(cell.trim());
    return values;
  }

  function startsTable(lines, i) {
    if (!lines[i].includes("|") || !lines[i + 1]?.includes("|")) return false;
    const separators = cells(lines[i + 1]);
    return separators.length === cells(lines[i]).length && separators.length > 0 &&
      separators.every(value => /^:?-{3,}:?$/.test(value));
  }

  function table(parent, lines, i) {
    const wrap = document.createElement("div");
    wrap.className = "table-wrap";
    const table = document.createElement("table");
    const columns = cells(lines[i]);
    const head = table.createTHead().insertRow();
    for (const name of columns) {
      const th = document.createElement("th");
      th.scope = "col";
      inline(th, name);
      head.append(th);
    }
    const body = table.createTBody();
    i += 2;
    while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
      const values = cells(lines[i]);
      if (values.length !== columns.length) break;
      const row = body.insertRow();
      for (const value of values) inline(row.insertCell(), value);
      i++;
    }
    wrap.append(table);
    parent.append(wrap);
    return i;
  }

  function list(parent, lines, i) {
    const stack = [];
    let match;
    while (i < lines.length && (match = bullet.exec(lines[i]))) {
      const indent = match[1].length;
      const ordered = /^\d/.test(match[2]);
      while (stack.length && stack.at(-1).indent > indent) stack.pop();
      if (stack.length && stack.at(-1).indent === indent && stack.at(-1).ordered !== ordered) stack.pop();
      if (!stack.length || stack.at(-1).indent < indent) {
        const node = document.createElement(ordered ? "ol" : "ul");
        if (ordered) node.start = parseInt(match[2], 10);
        const container = stack.at(-1)?.node.lastElementChild ?? parent;
        container.append(node);
        stack.push({indent, ordered, node});
      }
      const item = document.createElement("li");
      inline(item, match[3]);
      stack.at(-1).node.append(item);
      i++;
    }
    return i;
  }

  function startsBlock(lines, i) {
    const line = lines[i];
    return !line.trim() || heading.test(line) || bullet.test(line) || divider.test(line) ||
      quote.test(line) || fence.test(line) || startsTable(lines, i);
  }

  function blocks(parent, lines) {
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      const title = heading.exec(line);
      if (title) {
        const h = document.createElement("h" + title[1].length);
        inline(h, title[2]);
        parent.append(h);
        i++;
      } else if (fence.test(line)) {
        const pre = document.createElement("pre");
        const code = document.createElement("code");
        const content = [];
        i++;
        while (i < lines.length && !fence.test(lines[i])) content.push(lines[i++]);
        code.textContent = content.join("\n");
        pre.append(code);
        parent.append(pre);
        i++;
      } else if (divider.test(line)) {
        parent.append(document.createElement("hr"));
        i++;
      } else if (quote.test(line)) {
        const node = document.createElement("blockquote");
        const content = [];
        while (i < lines.length && quote.test(lines[i])) content.push(lines[i++].replace(quote, ""));
        blocks(node, content);
        parent.append(node);
      } else if (startsTable(lines, i)) {
        i = table(parent, lines, i);
      } else if (bullet.test(line)) {
        i = list(parent, lines, i);
      } else {
        const p = document.createElement("p");
        do {
          inline(p, lines[i].trim());
          const hardBreak = / {2,}$/.test(lines[i]);
          i++;
          if (i >= lines.length || startsBlock(lines, i)) break;
          p.append(hardBreak ? document.createElement("br") : " ");
        } while (i < lines.length);
        parent.append(p);
      }
    }
  }

  window.MLReader = {render(markdown) {
    const article = document.createElement("article");
    article.className = "md";
    blocks(article, String(markdown ?? "").replace(/\r\n?/g, "\n").split("\n"));
    return article;
  }};
})();
