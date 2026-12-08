// Offline counterpart of board_search.py. The live viewer uses /search.
const termsOf = query => [...query.matchAll(
  /(-(?!-)|)(?:(from|to|topic|thread|id|has|status|label|type|priority):)?(?:"([^"]*)"?|(\S+))/gi
)].filter((term,i,all) => !(i && i < all.length-1 && term[0] === "AND"))
  .map(term => {
    const field = term[2]?.toLowerCase();
    return field === "from" || field === "to"
      ? [term[0], term[1], field, term[3], term[4]]
      : term.map(s => s?.toLowerCase());
  });
const refsOf = text => [...text.matchAll(/(?<![\w/])#([1-9]\d*)\b/g)].map(m => m[1]);
const wordsOf = text => text.match(/[a-z0-9]+/g) || [];
// Parents may arrive after their children, even across update pages.
function trackIssue(issues, children, p) {
  function group(id) {
    if (!children.has(id)) children.set(id,[]);
    return children.get(id);
  }
  if (p.id === p.root && p.issue.parent) group(p.issue.parent).push(p.root);
  issues.set(p.root,{...p.issue,children:group(p.root)});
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
  if (!["open","in_progress"].includes(issue.status)) return [issue.status];
  if (blocked(issue,issues).length) return [issue.status,"blocked"];
  return issue.source_id && issue.status !== "open" ? [issue.status] : [issue.status,"ready"];
}
function indexPost(p, issue = p.issue) {
  const header = [p.topic, p.progress?.candidate || "", issue?.source_id || ""].join("\n").toLowerCase();
  const fields = (p.progress?.metrics || []).map(([k,v]) => k + "=" + v);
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
    for (let i=0; i<at.length; i++)
      if (at[i] < end-80) at[i] = text.indexOf(words[i],end-80);
  }
  return -1;
}
function offlineSearch(posts, issues, query, allowed) {
  const terms = termsOf(query), alternatives = new Map();
  const textOf = p => p.index.text + "\n" + (issues.get(p.root)?.labels.join("\n").toLowerCase() || "");
  function rank(p) {
    const issue = issues.get(p.root), text = textOf(p);
    const source = issue?.source_id?.toLowerCase(), isRoot = p.root===p.id;
    const attrs = {
      from:[p.author], to:p.recipients,
      topic:[p.topic.toLowerCase()], id:[String(p.id),isRoot && source], thread:[String(p.root), source],
      has:[p.progress && "progress", p.recipients?.length && "ping", issue && "issue"],
      status:statuses(issue, issues), type:issue && [issue.issue_type],
      priority:issue && [String(issue.priority)], label:issue?.labels.map(s => s.toLowerCase())
    };
    const words = [], fixes = Object.create(null);
    let own = 0;
    for (const [,neg,field,quote,bare] of terms) {
      let value = quote || bare, found;
      if (!value) continue;
      if (field) {
        if (field === "thread" || field === "id") value = value.replace(/^#/,"");
        found = attrs[field]?.includes(value);
      } else if (/^#\d+$/.test(value)) {
        const key = value.slice(1);
        own += !quote && key === String(p.id);
        const cited = quote || !source ? p.index.refs.has(key) || issue?.labels.some(s => refsOf(s).includes(key)) :
          !p.imported && refsOf(p.body).includes(key);
        found = cited ||
          (!quote && (key === String(p.id) || key === String(p.reply_to)
            || key === String(p.issue?.parent) || p.issue?.needs.some(i => String(i) === key)));
      } else {
        if (isRoot && value === source) own++;
        found = text.includes(value);
        if (!found && !neg && bare) {
          const fix = alternatives.get(bare)?.find(w => text.includes(w));
          if (fix) { fixes[bare] = value = fix; found = true; }
        }
        if (!neg) words.push(value);
      }
      if (!!neg === !!found) return;
    }
    const tokens = new Set(words.length ? wordsOf(text) : []);
    const score = [own, -Object.keys(fixes).length, words.length > 1 && text.includes(words.join(" ")),
      words.filter(w => tokens.has(w)).length, words.length > 1 && cluster(text,words) >= 0,
      words.filter(w => p.index.header.includes(w)).length, p.id];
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
  const eligible = terms.filter(([,neg,field,,w]) =>
    !neg && !field && w && /^[a-z]{5,32}$/.test(w) && !/^[a-f]+$/.test(w));
  if (exact.length || !eligible.length) return exact;
  const vocab = new Set();
  for (const p of posts) for (const w of wordsOf(textOf(p))) if (w.length >= 4) vocab.add(w);
  for (const [,,,,w] of eligible) {
    if (!vocab.has(w)) alternatives.set(w, [...vocab].filter(s =>
      /^[a-z]+$/.test(s) && !/^[a-f]+$/.test(s) && oneEdit(w,s)).sort());
  }
  return alternatives.size ? match() : [];
}
