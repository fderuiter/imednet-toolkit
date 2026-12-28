/*
 * Ranks search results so that guides come before Python internals.
 * Sphinx copies this file into searchtools.js (html_search_scorer in conf.py).
 */
var Scorer = {
  // Sphinx defaults
  objNameMatch: 11,
  objPartialMatch: 6,
  objPrio: { 0: 15, 1: 5, 2: -5 },
  objPrioDefault: 0,
  title: 15,
  partialTitle: 7,
  term: 5,
  partialTerm: 2,

  // The first pattern that matches the page decides how far it moves.
  pageBoosts: [
    [/^reference\/api\//, -60],
    [/^(adr|reference\/changelogs)\//, -40],
    [
      /^(how-to\/verification|reference\/(agent_rules|contributing|issue_management|live_test\w*|project_standards|refactoring_roadmaps|security_exceptions|test_skip_conditions|triage_playbook|verification_reports))$/,
      -40,
    ],
    [/^(tutorials\/examples\/|reference\/cli_reference$)/, -10],
    [/^(how-to|tutorials|guides)\//, 20],
    [/^reference\/glossary$/, 10],
  ],

  // ImednetSDK, records.list and study_key look like code. "export" does not.
  isCodeQuery: (query) => /[a-z][A-Z]|\w[._]\w|\(\)/.test(query),

  score: ([docname, , , , score]) => {
    const query = new URLSearchParams(window.location.search).get("q") || "";
    if (Scorer.isCodeQuery(query)) return score;
    const match = Scorer.pageBoosts.find(([pattern]) => pattern.test(docname));
    return match ? score + match[1] : score;
  },
};
