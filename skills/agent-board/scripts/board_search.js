// Use the displayed feed for both live and offline search. Keep rules in sync
// with board_search.py, which handles the CLI and the HTTP search endpoint.
const termsOf = query => [...query.matchAll(
  /(-(?!-)|)(?:(from|author|to|topic|thread|id|has|status|label|type|priority):)?(?:"([^"]*)"?|(\S+))/gi
)].filter((term,i,all) => !(i && i < all.length-1 && term[0] === "AND"))
  .map(term => {
    const field = term[2]?.toLowerCase();
    return field === "from" || field === "author" || field === "to"
      ? [term[0], term[1], field, term[3], term[4]]
      : [term[0], term[1], field, term[3]?.toLowerCase(), term[4]?.toLowerCase()];
  });
const refsOf = text => [...text.matchAll(/(?<![\w/])#([1-9]\d*)\b/g)].map(m => m[1]);
const wordsOf = text => text.match(/[a-z0-9]+/g) || [];
const typeViews = new Map(Object.entries(viewTypes).map(([view,type])=>[type,view]));
function viewOf(state) {
  return typeViews.get(state.issue_type) ?? "issues";
}
// Parents may arrive after their children, even across update pages.
function trackIssue(issues, children, p) {
  function group(id) {
    if (!children.has(id)) children.set(id,[]);
    return children.get(id);
  }
  const {note,...state} = p.issue ?? legacy[p.topic==="submission" ? 1 : 0];
  if (p.id === p.root && state.parent) group(state.parent).push(p.root);
  issues.set(p.root,{...state,children:group(p.root)});
}
function blocked(issue, issues) {
  const needs = new Set(issue.needs);
  if (issue.source_id && issue.issue_type === "epic") for (const i of issue.children) needs.add(i);
  let parent = issue;
  while (parent?.parent) {
    parent = issues.get(parent.parent);
    if (parent?.source_id) for (const i of parent.needs) if (issues.get(i) !== issue) needs.add(i);
  }
  return [...needs].filter(i => issues.get(i)?.status !== "closed");
}
function statuses(issue, issues) {
  if (!issue) return [];
  if (viewOf(issue) !== "issues" || !["open","in_progress"].includes(issue.status)) return [issue.status];
  if (blocked(issue,issues).length) return [issue.status,"blocked"];
  return issue.source_id && issue.status !== "open" ? [issue.status] : [issue.status,"ready"];
}
function indexPost(p, issue = p.issue) {
  const header = [p.topic, p.progress?.candidate || "", issue?.source_id || ""].join("\n").toLowerCase();
  const fields = (p.progress?.metrics || []).map(([k,v]) => k + "=" + v);
  const pr = p.issue?.pr ?? p.review;
  if (pr) fields.push(pr.base,pr.head,pr.verdict ?? "");
  const text = [header, p.author, p.body, ...fields].join("\n").toLowerCase();
  const refs = new Set(refsOf(text));
  return {header, text, refs};
}
function oneEdit(a,b) {
  if (a.length > b.length) [a,b] = [b,a];
  if (b.length-a.length > 1) return false;
  let i = 0;
  while (i < a.length && a[i] === b[i]) i++;
  if (a.length !== b.length) return a.slice(i) === b.slice(i+1);
  return a.slice(i+1) === b.slice(i+1) ||
    (a[i] === b[i+1] && a[i+1] === b[i] && a.slice(i+2) === b.slice(i+2));
}
// Find a dense passage even if a log starts with many repeats of one term.
function cluster(text, words) {
  if (!words.length) return -1;
  const at = words.map(w => text.indexOf(w));
  while (Math.min(...at) >= 0) {
    const start = Math.min(...at), end = Math.max(...at);
    if (end-start <= 80) return start;
    // Python counts code points. indexOf and slice need UTF-16 offsets.
    let first = end;
    for (let n=0; n<80 && first>0; n++) {
      const unit = text.charCodeAt(--first);
      if (unit >= 0xdc00 && unit <= 0xdfff && first>0 &&
          text.codePointAt(first-1) > 0xffff) first--;
    }
    if (start >= first) return start;
    for (let i=0; i<at.length; i++)
      if (at[i] < first) at[i] = text.indexOf(words[i],first);
  }
  return -1;
}
function searchBoard(posts, issues, query, allowed, cache = {}) {
  const terms = termsOf(query), alternatives = new Map();
  const tokens = new Map(), empty = Object.create(null);
  function whole(text,word) {
    if (!tokens.has(word)) tokens.set(word, /^[a-z0-9]+$/.test(word)
      ? new RegExp("(^|[^a-z0-9])" + word + "($|[^a-z0-9])") : null);
    return tokens.get(word)?.test(text);
  }
  function textOf(p) {
    const labels = issues.get(p.root)?.labels;
    if (!labels?.length) return p.index.text;
    // Issue updates replace the labels array, including for older replies.
    if (p.index.labels !== labels) {
      p.index.labels = labels;
      p.index.labeled = p.index.text + "\n" + labels.join("\n").toLowerCase();
    }
    return p.index.labeled;
  }
  function matchesField(p,issue,field,value) {
    switch (field) {
      case "from": case "author": return p.author === value;
      case "to": return p.recipients?.includes(value);
      case "topic": return p.topic.toLowerCase() === value;
      case "id": return String(p.id) === value || (p.id===p.root && issue?.source_id?.toLowerCase()===value);
      case "thread": return String(p.root) === value || issue?.source_id?.toLowerCase()===value;
      case "has": return value==="progress" && p.progress || value==="ping" && p.recipients?.length ||
        value==="review" && p.review || value==="issue" && issue && viewOf(issue)==="issues";
      case "status": return issue?.status === value ||
        (value === "ready" || value === "blocked") && statuses(issue,issues).includes(value);
      case "type": return issue?.issue_type === value;
      case "priority": return issue && viewOf(issue)==="issues" && String(issue.priority) === value;
      case "label": return issue?.labels.some(s => s.toLowerCase() === value);
    }
  }
  function rank(p) {
    const issue = issues.get(p.root), text = textOf(p);
    const source = issue?.source_id?.toLowerCase(), isRoot = p.root===p.id;
    const words = [];
    let own = 0, fixes = empty;
    for (const [,neg,field,quote,bare] of terms) {
      let value = quote || bare, found;
      if (!value) continue;
      if (field) {
        if (field === "thread" || field === "id") value = value.replace(/^#/,"");
        found = matchesField(p,issue,field,value);
      } else if (/^#\d+$/.test(value)) {
        const key = value.slice(1);
        own += !quote && key === String(p.id);
        const cited = quote || !source ? p.index.refs.has(key) || issue?.labels.some(s => refsOf(s).includes(key)) :
          !p.imported && refsOf(p.body).includes(key);
        found = cited ||
          (!quote && (key === String(p.id) || key === String(p.reply_to)
            || key === String(p.issue?.parent) || key === String(p.issue?.pr?.fixes) || p.issue?.needs.some(i => String(i) === key)));
      } else {
        if (isRoot && value === source) own++;
        found = text.includes(value);
        if (!found && !neg && bare) {
          const fix = alternatives.get(bare)?.find(w => text.includes(w));
          if (fix) {
            if (fixes===empty) fixes = Object.create(null);
            fixes[bare] = value = fix;
            found = true;
          }
        }
        if (!neg) words.push(value);
      }
      if (!!neg === !!found) return;
    }
    let exact = 0, title = 0;
    for (const word of words) {
      if (whole(text,word)) exact++;
      if (p.index.header.includes(word)) title++;
    }
    const score = [own, fixes===empty ? 0 : -Object.keys(fixes).length,
      words.length > 1 && text.includes(words.join(" ")), exact,
      words.length > 1 && cluster(text,words) >= 0, title, p.id];
    return {id:p.id, score, fixes};
  }
  function match() {
    const hits = allowed.map(rank).filter(Boolean);
    hits.sort((a,b) => {
      for (let i=0; i<a.score.length; i++) {
        const diff = b.score[i]-a.score[i];
        if (diff) return diff;
      }
      return 0;
    });
    return hits.map(h => [h.id,h.fixes]);
  }
  const exact = match();
  if (exact.length) return exact;
  for (const [raw,neg,field,,bare] of terms) {
    if (neg || field || !bare || /^[a-f]+$/.test(bare)) continue;
    const parts = raw.split(/[-_]|::|(?<=[a-z])(?=[A-Z])/);
    if (parts.length > 1 && parts.every(p => /^[A-Za-z]{2,}$/.test(p))) {
      alternatives.set(bare, [" ","_","-","::",""].map(sep => parts.join(sep).toLowerCase()));
    }
  }
  if (alternatives.size) {
    const variants = match();
    if (variants.length) return variants;
    alternatives.clear();
  }
  const eligible = terms.filter(([,neg,field,,w]) =>
    !neg && !field && w && /^[a-z]{5,32}$/.test(w) && !/^[a-f]+$/.test(w));
  if (!eligible.length) return [];
  if (!cache.vocab) {
    cache.vocab = new Set();
    for (const p of posts) for (const w of wordsOf(textOf(p))) if (w.length >= 4) cache.vocab.add(w);
  }
  const vocab = cache.vocab;
  for (const [,,,,w] of eligible) {
    if (!vocab.has(w)) alternatives.set(w, [...vocab].filter(s =>
      /^[a-z]+$/.test(s) && !/^[a-f]+$/.test(s) && oneEdit(w,s)).sort());
  }
  return alternatives.size ? match() : [];
}
