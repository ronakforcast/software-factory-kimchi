'use strict'

const ANALYTICS_COMPLEXITIES = ['low', 'medium', 'high', 'unknown']
const ANALYTICS_STALE_MS = 24 * 60 * 60 * 1000
let analyticsState = null

function analyticsEsc(value) {
  return String(value).replace(/[&<>"']/g, (character) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[character])
}

function analyticsRate(numerator, denominator) {
  return { numerator, denominator, value: denominator ? numerator / denominator : null }
}

function analyticsOutcomes(merged = 0, rejected = 0) {
  const terminal = merged + rejected
  return {
    merged, rejected, terminal,
    merged_rate: analyticsRate(merged, terminal),
    rejected_rate: analyticsRate(rejected, terminal),
  }
}

function analyticsEmptyCostRaw() {
  return Object.fromEntries(ANALYTICS_COMPLEXITIES.map((name) =>
    [name, { eligible_jobs: 0, partial_jobs: 0, total_usd: 0 }]))
}

function analyticsFinalizeCost(raw) {
  const groups = {}
  for (const name of ANALYTICS_COMPLEXITIES) {
    const group = raw[name]
    groups[name] = {
      eligible_jobs: group.eligible_jobs,
      partial_jobs: group.partial_jobs,
      total_usd: group.total_usd,
      mean_usd: group.eligible_jobs ? group.total_usd / group.eligible_jobs : null,
    }
  }
  return {
    currency: 'USD',
    basis: 'API-equivalent cumulative job cost at snapshot generation; active and waiting job costs are partial.',
    active_costs_are_partial: true,
    groups,
  }
}

function analyticsFinalizeIntervention(raw) {
  return {
    interventions: raw.interventions,
    retained_jobs: raw.retained_jobs,
    rate: analyticsRate(raw.interventions, raw.retained_jobs),
    basis: 'Observed intervention evidence up to snapshot generation, not eventual lifetime need.',
  }
}

function analyticsFinalizeRounds(raw) {
  const distribution = {}
  for (const key of Object.keys(raw.distribution).sort((a, b) => Number(a) - Number(b))) {
    distribution[key] = raw.distribution[key]
  }
  return {
    eligible_jobs: Object.values(distribution).reduce((sum, count) => sum + count, 0),
    unknown_rounds: raw.unknown_rounds,
    distribution,
    basis: 'Current or final recorded round, not completed reviews or rounds to success.',
  }
}

function analyticsIsoWeek(value) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) throw new Error('Invalid generation timestamp')
  const day = (date.getUTCDay() + 6) % 7
  const monday = new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate() - day))
  const sunday = new Date(monday)
  sunday.setUTCDate(sunday.getUTCDate() + 6)
  const thursday = new Date(monday)
  thursday.setUTCDate(thursday.getUTCDate() + 3)
  const isoYear = thursday.getUTCFullYear()
  const januaryFourth = new Date(Date.UTC(isoYear, 0, 4))
  const firstMonday = new Date(januaryFourth)
  firstMonday.setUTCDate(firstMonday.getUTCDate() - ((januaryFourth.getUTCDay() + 6) % 7))
  const week = 1 + Math.round((monday - firstMonday) / (7 * 86400000))
  const dateLabel = (item) => item.toISOString().slice(0, 10)
  return {
    period: `${isoYear}-W${String(week).padStart(2, '0')}`,
    week_start: dateLabel(monday),
    week_end: dateLabel(sunday),
  }
}

function analyticsRequire(condition, message) {
  if (!condition) throw new Error(`Invalid analytics snapshot: ${message}`)
}

function analyticsFinite(value) {
  return typeof value === 'number' && Number.isFinite(value)
}

function analyticsValidateSnapshot(snapshot) {
  analyticsRequire(snapshot && typeof snapshot === 'object' && snapshot.schema_version === 1, 'unsupported schema version')
  analyticsRequire(typeof snapshot.generated_at === 'string' && !Number.isNaN(Date.parse(snapshot.generated_at)), 'generated_at')
  analyticsRequire(snapshot.source && ['discovered_jobs', 'readable_jobs', 'skipped_jobs'].every((key) =>
    analyticsFinite(snapshot.source[key])), 'source counts')
  analyticsRequire(snapshot.coverage && typeof snapshot.coverage === 'object', 'coverage')
  for (const key of ['started', 'outcome_completion', 'cost', 'intervention', 'round']) {
    analyticsRequire(snapshot.coverage[key] && Object.values(snapshot.coverage[key]).every(analyticsFinite), `coverage.${key}`)
  }
  analyticsRequire(snapshot.coverage.complexity && ANALYTICS_COMPLEXITIES.every((name) =>
    analyticsFinite(snapshot.coverage.complexity[name])), 'coverage.complexity')
  analyticsRequire(Array.isArray(snapshot.warnings), 'warnings')

  analyticsRequire(snapshot.throughput && analyticsFinite(snapshot.throughput.all_time?.started) &&
    analyticsFinite(snapshot.throughput.all_time?.completed), 'throughput.all_time')
  analyticsRequire(Array.isArray(snapshot.throughput.by_day) && Array.isArray(snapshot.throughput.by_week), 'throughput periods')
  for (const record of [...snapshot.throughput.by_day, ...snapshot.throughput.by_week]) {
    analyticsRequire(typeof record.period === 'string' && analyticsFinite(record.started) && analyticsFinite(record.completed), 'throughput period values')
  }
  analyticsRequire(snapshot.outcomes && analyticsFinite(snapshot.outcomes.all_time?.merged) &&
    analyticsFinite(snapshot.outcomes.all_time?.rejected) && Array.isArray(snapshot.outcomes.by_week), 'outcomes')
  for (const record of snapshot.outcomes.by_week) {
    analyticsRequire(typeof record.period === 'string' && analyticsFinite(record.merged) && analyticsFinite(record.rejected), 'outcome period values')
  }
  const validateCost = (section) => section && ANALYTICS_COMPLEXITIES.every((name) => {
    const group = section.groups?.[name]
    return group && ['eligible_jobs', 'partial_jobs', 'total_usd'].every((key) => analyticsFinite(group[key]))
  })
  analyticsRequire(snapshot.cost_by_complexity && validateCost(snapshot.cost_by_complexity.all_time) &&
    Array.isArray(snapshot.cost_by_complexity.by_week), 'cost_by_complexity')
  for (const record of snapshot.cost_by_complexity.by_week) {
    analyticsRequire(typeof record.period === 'string' && validateCost(record), 'cost period values')
  }
  const validIntervention = (record) => record && analyticsFinite(record.interventions) && analyticsFinite(record.retained_jobs)
  analyticsRequire(validIntervention(snapshot.intervention?.all_time) && Array.isArray(snapshot.intervention?.by_week), 'intervention')
  for (const record of snapshot.intervention.by_week) {
    analyticsRequire(typeof record.period === 'string' && validIntervention(record), 'intervention period values')
  }
  const validRounds = (record) => record && record.distribution && typeof record.distribution === 'object' &&
    analyticsFinite(record.unknown_rounds) && Object.values(record.distribution).every(analyticsFinite)
  analyticsRequire(validRounds(snapshot.rounds?.all_time) && Array.isArray(snapshot.rounds?.by_week), 'rounds')
  for (const record of snapshot.rounds.by_week) {
    analyticsRequire(typeof record.period === 'string' && validRounds(record), 'round period values')
  }
  return snapshot
}

function analyticsPeriodSeed(record) {
  return { period: record.period, week_start: record.week_start, week_end: record.week_end }
}

function analyticsMapPeriod(map, record, factory) {
  if (!map.has(record.period)) map.set(record.period, { ...analyticsPeriodSeed(record), ...factory() })
  return map.get(record.period)
}

function analyticsAddCost(raw, section) {
  for (const name of ANALYTICS_COMPLEXITIES) {
    raw[name].eligible_jobs += section.groups[name].eligible_jobs
    raw[name].partial_jobs += section.groups[name].partial_jobs
    raw[name].total_usd += section.groups[name].total_usd
  }
}

function analyticsAddRounds(raw, section) {
  raw.unknown_rounds += section.unknown_rounds
  for (const [round, count] of Object.entries(section.distribution)) {
    raw.distribution[round] = (raw.distribution[round] || 0) + count
  }
}

function analyticsCombine(entries, now = Date.now()) {
  const sources = entries.map((entry) => ({
    name: entry.name,
    generated_at: entry.snapshot?.generated_at || null,
    available: Boolean(entry.snapshot),
    ...(entry.error ? { error: String(entry.error) } : {}),
  }))
  const valid = entries.filter((entry) => entry.snapshot)
  const latest = valid.length ? valid.reduce((newest, entry) =>
    Date.parse(entry.snapshot.generated_at) > Date.parse(newest.snapshot.generated_at) ? entry : newest).snapshot.generated_at : null
  const source = {
    registered_sources: entries.length,
    available_snapshots: valid.length,
    unavailable_sources: entries.length - valid.length,
    discovered_jobs: 0,
    readable_jobs: 0,
    skipped_jobs: 0,
  }
  const coverage = {
    started: { eligible: 0, excluded: 0 },
    outcome_completion: { terminal_jobs: 0, eligible: 0, excluded: 0 },
    complexity: { low: 0, medium: 0, high: 0, unknown: 0 },
    cost: { eligible: 0, excluded: 0 },
    intervention: { eligible: 0, excluded: 0 },
    round: { eligible: 0, excluded: 0, unknown: 0 },
  }
  const warnings = entries.filter((entry) => entry.error).map((entry) => ({
    source: entry.name,
    code: 'source_unavailable',
    message: `Snapshot unavailable: ${entry.error}. Its history is not counted as zero.`,
    job_ids: [],
    omitted_job_ids: 0,
    excluded_jobs: 0,
  }))
  const days = new Map()
  const weeks = new Map()
  const outcomeWeeks = new Map()
  const costWeeks = new Map()
  const interventionWeeks = new Map()
  const roundWeeks = new Map()
  const throughput = { started: 0, completed: 0 }
  const allOutcomes = { merged: 0, rejected: 0 }
  const allCost = analyticsEmptyCostRaw()
  const allIntervention = { interventions: 0, retained_jobs: 0 }
  const allRounds = { distribution: {}, unknown_rounds: 0 }

  for (const entry of valid) {
    const snapshot = entry.snapshot
    const generatedMs = Date.parse(snapshot.generated_at)
    if (now - generatedMs > ANALYTICS_STALE_MS) {
      warnings.push({
        source: entry.name, code: 'stale_snapshot',
        message: `Generated more than 24 hours ago (${snapshot.generated_at}); run factory/bin/metrics in this checkout and reload.`,
        job_ids: [], omitted_job_ids: 0, excluded_jobs: 0,
      })
    }
    for (const warning of snapshot.warnings) warnings.push({ ...warning, source: entry.name })
    for (const key of ['discovered_jobs', 'readable_jobs', 'skipped_jobs']) source[key] += snapshot.source[key]
    for (const key of Object.keys(coverage)) {
      for (const field of Object.keys(coverage[key])) coverage[key][field] += snapshot.coverage[key][field]
    }

    throughput.started += snapshot.throughput.all_time.started
    throughput.completed += snapshot.throughput.all_time.completed
    for (const record of snapshot.throughput.by_day) {
      const target = analyticsMapPeriod(days, record, () => ({ started: 0, completed: 0 }))
      target.started += record.started
      target.completed += record.completed
    }
    for (const record of snapshot.throughput.by_week) {
      const target = analyticsMapPeriod(weeks, record, () => ({ started: 0, completed: 0 }))
      target.started += record.started
      target.completed += record.completed
    }

    allOutcomes.merged += snapshot.outcomes.all_time.merged
    allOutcomes.rejected += snapshot.outcomes.all_time.rejected
    for (const record of snapshot.outcomes.by_week) {
      const target = analyticsMapPeriod(outcomeWeeks, record, () => ({ merged: 0, rejected: 0 }))
      target.merged += record.merged
      target.rejected += record.rejected
    }

    analyticsAddCost(allCost, snapshot.cost_by_complexity.all_time)
    for (const record of snapshot.cost_by_complexity.by_week) {
      const target = analyticsMapPeriod(costWeeks, record, analyticsEmptyCostRaw)
      analyticsAddCost(target, record)
    }

    allIntervention.interventions += snapshot.intervention.all_time.interventions
    allIntervention.retained_jobs += snapshot.intervention.all_time.retained_jobs
    for (const record of snapshot.intervention.by_week) {
      const target = analyticsMapPeriod(interventionWeeks, record, () => ({ interventions: 0, retained_jobs: 0 }))
      target.interventions += record.interventions
      target.retained_jobs += record.retained_jobs
    }

    analyticsAddRounds(allRounds, snapshot.rounds.all_time)
    for (const record of snapshot.rounds.by_week) {
      const target = analyticsMapPeriod(roundWeeks, record, () => ({ distribution: {}, unknown_rounds: 0 }))
      analyticsAddRounds(target, record)
    }
  }

  const sorted = (map, finalize = (value) => value) => [...map.values()]
    .sort((a, b) => a.period.localeCompare(b.period))
    .map((record) => ({ period: record.period, ...(record.week_start ? {
      week_start: record.week_start, week_end: record.week_end,
    } : {}), ...finalize(record) }))
  const combined = {
    schema_version: 1,
    generated_at: latest,
    sources,
    source,
    coverage,
    warnings,
    throughput: {
      all_time: throughput,
      by_day: sorted(days, ({ started, completed }) => ({ started, completed })),
      by_week: sorted(weeks, ({ started, completed }) => ({ started, completed })),
    },
    outcomes: {
      all_time: analyticsOutcomes(allOutcomes.merged, allOutcomes.rejected),
      by_week: sorted(outcomeWeeks, ({ merged, rejected }) => analyticsOutcomes(merged, rejected)),
    },
    cost_by_complexity: {
      all_time: analyticsFinalizeCost(allCost),
      by_week: sorted(costWeeks, analyticsFinalizeCost),
    },
    intervention: {
      all_time: analyticsFinalizeIntervention(allIntervention),
      by_week: sorted(interventionWeeks, analyticsFinalizeIntervention),
    },
    rounds: {
      all_time: analyticsFinalizeRounds(allRounds),
      by_week: sorted(roundWeeks, analyticsFinalizeRounds),
    },
    current_week: null,
  }
  if (latest) {
    const week = analyticsIsoWeek(latest)
    const matching = (records) => records.find((record) => record.period === week.period)
    combined.current_week = {
      ...week,
      throughput: matching(combined.throughput.by_week) || { started: 0, completed: 0 },
      outcomes: matching(combined.outcomes.by_week) || analyticsOutcomes(),
      cost_by_complexity: matching(combined.cost_by_complexity.by_week) || analyticsFinalizeCost(analyticsEmptyCostRaw()),
      intervention: matching(combined.intervention.by_week) || analyticsFinalizeIntervention({ interventions: 0, retained_jobs: 0 }),
      rounds: matching(combined.rounds.by_week) || analyticsFinalizeRounds({ distribution: {}, unknown_rounds: 0 }),
    }
    combined.current_week.throughput = {
      started: combined.current_week.throughput.started,
      completed: combined.current_week.throughput.completed,
    }
  }
  return combined
}

async function analyticsLoadEntry(repo) {
  let url
  try {
    if (repo.local) {
      url = new URL('metrics.json', document.baseURI).href
    } else {
      const checkoutJobs = new URL('factory/jobs/', repo.base).href
      try {
        await fetchText(checkoutJobs)
        url = new URL('factory/metrics.json', repo.base).href
      } catch {
        // A direct jobs-directory registration can use its parent factory/metrics.json.
        url = new URL('../metrics.json', repo.base).href
      }
    }
    const snapshot = analyticsValidateSnapshot(JSON.parse(await fetchText(url)))
    return { name: repo.name, snapshot }
  } catch (error) {
    return { name: repo.name, error: error.message, url }
  }
}

async function loadAnalyticsData() {
  let registry
  try {
    registry = await loadRegistry()
  } catch (error) {
    if (error.status === 404) registry = [{ name: 'Local', base: document.baseURI, local: true }]
    else return analyticsCombine([{ name: 'Repository registry', error: error.message }])
  }
  if (!registry.length) return analyticsCombine([{ name: 'Repository registry', error: 'repos.json contains no sources' }])
  return analyticsCombine(await Promise.all(registry.map(analyticsLoadEntry)))
}

function analyticsMoney(value) {
  return value === null || value === undefined ? '—' : `$${Number(value).toFixed(2)}`
}

function analyticsRateText(rate) {
  const percentage = rate.value === null ? '—' : `${(rate.value * 100).toFixed(1)}%`
  return `${percentage} (${rate.numerator}/${rate.denominator})`
}

function analyticsTable(caption, headers, rows) {
  const body = rows.length
    ? rows.map((row) => `<tr>${row.map((cell) => `<td>${cell}</td>`).join('')}</tr>`).join('')
    : `<tr><td colspan="${headers.length}"><span class="analytics-empty">No observed values.</span></td></tr>`
  return `<div class="analytics-table-wrap"><table class="analytics-table"><caption>${analyticsEsc(caption)}</caption><thead><tr>${headers.map((header) => `<th scope="col">${analyticsEsc(header)}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table></div>`
}

function analyticsBar(value, maximum) {
  const width = maximum > 0 ? Math.max(0, Math.min(100, value / maximum * 100)) : 0
  return `<span class="analytics-value">${analyticsEsc(value)}</span><span class="analytics-bar" aria-hidden="true"><span style="width:${width}%"></span></span>`
}

function analyticsOutcomeTable(caption, record) {
  return analyticsTable(caption, ['Outcome', 'Jobs', 'Rate (numerator / denominator)'], [
    ['Merged', analyticsEsc(record.merged), analyticsEsc(analyticsRateText(record.merged_rate))],
    ['Rejected', analyticsEsc(record.rejected), analyticsEsc(analyticsRateText(record.rejected_rate))],
    ['Terminal total', analyticsEsc(record.terminal), '—'],
  ])
}

function analyticsCostRows(section, includePeriod = false) {
  return section.flatMap((record) => ANALYTICS_COMPLEXITIES.map((name) => {
    const group = record.groups[name]
    return [...(includePeriod ? [analyticsEsc(record.period)] : []), analyticsEsc(name), analyticsEsc(group.eligible_jobs),
      analyticsEsc(group.partial_jobs), analyticsEsc(analyticsMoney(group.total_usd)), analyticsEsc(analyticsMoney(group.mean_usd))]
  }))
}

function analyticsCostTable(caption, section) {
  return analyticsTable(caption,
    ['Complexity', 'Eligible jobs', 'Partial jobs', 'Total API-equivalent USD', 'Mean USD / eligible job'],
    analyticsCostRows([section]))
}

function analyticsInterventionTable(caption, record) {
  return analyticsTable(caption, ['Observed interventions', 'Retained jobs', 'Rate (numerator / denominator)'], [[
    analyticsEsc(record.interventions), analyticsEsc(record.retained_jobs), analyticsEsc(analyticsRateText(record.rate)),
  ]])
}

function analyticsRoundRows(records, includePeriod = false) {
  return records.flatMap((record) => {
    const rows = Object.entries(record.distribution).map(([round, count]) =>
      [...(includePeriod ? [analyticsEsc(record.period)] : []), analyticsEsc(round), analyticsEsc(count)])
    if (record.unknown_rounds || !rows.length) rows.push([
      ...(includePeriod ? [analyticsEsc(record.period)] : []), 'unknown', analyticsEsc(record.unknown_rounds),
    ])
    return rows
  })
}

function analyticsRoundsTable(caption, record) {
  return analyticsTable(caption, ['Recorded round', 'Jobs'], analyticsRoundRows([record]))
}

function analyticsCoverageTable(coverage) {
  const rows = Object.entries(coverage).flatMap(([metric, values]) =>
    Object.entries(values).map(([field, value]) => [analyticsEsc(metric), analyticsEsc(field), analyticsEsc(value)]))
  return analyticsTable('Data coverage and exclusions by metric', ['Metric', 'Coverage field', 'Jobs'], rows)
}

function analyticsSourcesTable(sources) {
  return analyticsTable('Snapshot sources (reload does not regenerate them)', ['Source', 'Status', 'Generated at (RFC 3339 UTC)'],
    sources.map((source) => [analyticsEsc(source.name), source.available ? 'loaded' : 'unavailable — incomplete coverage',
      analyticsEsc(source.generated_at || '—')]))
}

function analyticsRender(data) {
  const sources = analyticsSourcesTable(data.sources)
  if (!data.current_week) {
    return `${sources}<div class="analytics-empty-state"><h3>No analytics snapshot loaded</h3><p>Run <code>factory/bin/metrics</code> in each checkout, then choose Reload snapshot. Missing snapshots are not zero-history repositories.</p></div>`
  }
  const week = data.current_week
  const maximumDay = Math.max(0, ...data.throughput.by_day.flatMap((record) => [record.started, record.completed]))
  const maximumWeek = Math.max(0, ...data.throughput.by_week.flatMap((record) => [record.started, record.completed]))
  const dailyRows = data.throughput.by_day.map((record) => [analyticsEsc(record.period),
    analyticsBar(record.started, maximumDay), analyticsBar(record.completed, maximumDay)])
  const throughputRows = data.throughput.by_week.map((record) => [analyticsEsc(record.period),
    analyticsBar(record.started, maximumWeek), analyticsBar(record.completed, maximumWeek)])
  const outcomeRows = data.outcomes.by_week.map((record) => [analyticsEsc(record.period), analyticsEsc(record.merged),
    analyticsEsc(record.rejected), analyticsEsc(analyticsRateText(record.merged_rate)), analyticsEsc(analyticsRateText(record.rejected_rate))])
  const weeklyCosts = data.cost_by_complexity.by_week
  const interventionRows = data.intervention.by_week.map((record) => [analyticsEsc(record.period), analyticsEsc(record.interventions),
    analyticsEsc(record.retained_jobs), analyticsEsc(analyticsRateText(record.rate))])
  const summaryCards = [
    ['Started this week', week.throughput.started],
    ['Completed this week', week.throughput.completed],
    ['Terminal outcomes', week.outcomes.terminal],
    ['Observed interventions', week.intervention.interventions],
  ].map(([label, value]) => `<div class="analytics-kpi"><span>${analyticsEsc(label)}</span><strong>${analyticsEsc(value)}</strong></div>`).join('')

  return `${sources}
    <p class="analytics-note">Outcome trends use valid terminal <code>ended</code> weeks. Cost, intervention, and round trends use valid <code>started</code>-week cohorts. Active and waiting costs are cumulative and partial; intervention is observed through generation, not a prediction.</p>
    <section class="analytics-block" aria-labelledby="week-summary-title">
      <h3 id="week-summary-title">Current ISO week · ${analyticsEsc(week.period)}</h3>
      <p class="analytics-note">${analyticsEsc(week.week_start)} Monday through ${analyticsEsc(week.week_end)} Sunday, based on the latest loaded generation timestamp.</p>
      <div class="analytics-kpis">${summaryCards}</div>
      <div class="analytics-grid">
        ${analyticsOutcomeTable('Outcomes completed this week', week.outcomes)}
        ${analyticsInterventionTable('Jobs started this week: observed intervention', week.intervention)}
      </div>
      ${analyticsCostTable('Jobs started this week: cumulative cost by complexity', week.cost_by_complexity)}
      ${analyticsRoundsTable('Jobs started this week: recorded round distribution', week.rounds)}
    </section>
    <section class="analytics-block" aria-labelledby="all-time-title">
      <h3 id="all-time-title">All retained jobs</h3>
      <div class="analytics-grid">
        ${analyticsOutcomeTable('All-time terminal outcomes', data.outcomes.all_time)}
        ${analyticsInterventionTable('All-time observed intervention', data.intervention.all_time)}
      </div>
      ${analyticsCostTable('All-time cumulative cost by complexity', data.cost_by_complexity.all_time)}
      ${analyticsRoundsTable('All-time recorded round distribution', data.rounds.all_time)}
      ${analyticsCoverageTable(data.coverage)}
    </section>
    <section class="analytics-block" aria-labelledby="trends-title">
      <h3 id="trends-title">Retained-data trends</h3>
      ${analyticsTable('Daily issue-processing events (UTC)', ['UTC day', 'Started', 'Completed'], dailyRows)}
      ${analyticsTable('Weekly issue-processing events (ISO weeks)', ['ISO week', 'Started', 'Completed'], throughputRows)}
      ${analyticsTable('Weekly outcomes by valid terminal ended week', ['ISO week', 'Merged', 'Rejected', 'Merged rate (n/d)', 'Rejected rate (n/d)'], outcomeRows)}
      ${analyticsTable('Weekly started cohorts: cumulative cost', ['Started ISO week', 'Complexity', 'Eligible jobs', 'Partial jobs', 'Total USD', 'Mean USD'], analyticsCostRows(weeklyCosts, true))}
      ${analyticsTable('Weekly started cohorts: observed intervention', ['Started ISO week', 'Interventions', 'Retained jobs', 'Rate (n/d)'], interventionRows)}
      ${analyticsTable('Weekly started cohorts: recorded rounds', ['Started ISO week', 'Recorded round', 'Jobs'], analyticsRoundRows(data.rounds.by_week, true))}
    </section>`
}

function renderAnalytics(data) {
  analyticsState = data
  for (const id of ['analytics-export-json', 'analytics-export-csv']) document.getElementById(id).disabled = false
  const latest = data.generated_at ? `Latest generation: ${data.generated_at}` : 'No snapshot generated timestamp available'
  document.getElementById('analytics-generated').textContent =
    `${latest} · ${data.source.available_snapshots}/${data.source.registered_sources} sources loaded`
  document.getElementById('analytics-warning').innerHTML = data.warnings.map((warning) =>
    `<div class="analytics-warning" role="alert"><strong>${analyticsEsc(warning.source || 'snapshot')} · ${analyticsEsc(warning.code)}</strong>: ${analyticsEsc(warning.message)}${warning.job_ids?.length ? ` Jobs: ${analyticsEsc(warning.job_ids.join(', '))}${warning.omitted_job_ids ? ` and ${analyticsEsc(warning.omitted_job_ids)} more` : ''}` : ''}</div>`).join('')
  document.getElementById('analytics-content').innerHTML = analyticsRender(data)
}

async function refreshAnalytics() {
  const button = document.getElementById('analytics-reload')
  button.disabled = true
  button.textContent = 'Loading…'
  try {
    renderAnalytics(await loadAnalyticsData())
  } catch (error) {
    document.getElementById('analytics-warning').innerHTML =
      `<div class="analytics-warning" role="alert">${analyticsEsc(error.message)}. Fix the snapshot and choose Reload snapshot.</div>`
  } finally {
    button.disabled = false
    button.textContent = 'Reload snapshot'
  }
}

function analyticsCsvCell(value) {
  if (value === null || value === undefined || (typeof value === 'number' && !Number.isFinite(value))) return '""'
  return `"${String(value).replace(/"/g, '""')}"`
}

function analyticsCsvRows(data) {
  const rows = []
  const add = (section, period, group, metric, value, source = 'combined') =>
    rows.push({ source, section, period, group, metric, value })
  const flatten = (section, period, group, record, prefix = '') => {
    for (const key of Object.keys(record).sort()) {
      if (['period', 'week_start', 'week_end', 'groups', 'distribution'].includes(key)) continue
      const value = record[key]
      const metric = prefix ? `${prefix}.${key}` : key
      if (value !== null && typeof value === 'object' && !Array.isArray(value)) flatten(section, period, group, value, metric)
      else if (!Array.isArray(value)) add(section, period, group, metric, value)
    }
  }
  add('metadata', '', 'schema', 'schema_version', data.schema_version)
  add('metadata', '', 'combined', 'generated_at', data.generated_at)
  for (const source of data.sources) {
    add('source', '', 'snapshot', 'generated_at', source.generated_at, source.name)
    add('source', '', 'snapshot', 'available', source.available, source.name)
    if (source.error) add('source', '', 'snapshot', 'error', source.error, source.name)
  }
  for (const warning of data.warnings) {
    const source = warning.source || 'combined'
    add('warning', '', warning.code, 'message', warning.message, source)
    add('warning', '', warning.code, 'excluded_jobs', warning.excluded_jobs, source)
    add('warning', '', warning.code, 'job_ids', (warning.job_ids || []).join('|'), source)
    add('warning', '', warning.code, 'omitted_job_ids', warning.omitted_job_ids, source)
  }
  flatten('source', '', 'combined', data.source)
  flatten('coverage', '', 'combined', data.coverage)
  const addSection = (name, section, cost = false) => {
    flatten(`${name}_all_time`, 'all_time', 'combined', section.all_time)
    for (const period of ['by_day', 'by_week']) {
      for (const record of section[period] || []) {
        if (cost) {
          for (const name of ANALYTICS_COMPLEXITIES) flatten(`${name}_${period}`, record.period, name, record.groups[name])
        } else if (name === 'rounds') {
          flatten(`${name}_${period}`, record.period, 'combined', record)
          for (const [round, count] of Object.entries(record.distribution)) add(`${name}_${period}`, record.period, `round:${round}`, 'count', count)
        } else flatten(`${name}_${period}`, record.period, 'combined', record)
      }
    }
  }
  addSection('throughput', data.throughput)
  addSection('outcomes', data.outcomes)
  for (const name of ANALYTICS_COMPLEXITIES) flatten('cost_by_complexity_all_time', 'all_time', name, data.cost_by_complexity.all_time.groups[name])
  for (const record of data.cost_by_complexity.by_week) {
    for (const name of ANALYTICS_COMPLEXITIES) flatten('cost_by_complexity_by_week', record.period, name, record.groups[name])
  }
  addSection('intervention', data.intervention)
  flatten('rounds_all_time', 'all_time', 'combined', data.rounds.all_time)
  for (const [round, count] of Object.entries(data.rounds.all_time.distribution)) add('rounds_all_time', 'all_time', `round:${round}`, 'count', count)
  for (const record of data.rounds.by_week) {
    flatten('rounds_by_week', record.period, 'combined', record)
    for (const [round, count] of Object.entries(record.distribution)) add('rounds_by_week', record.period, `round:${round}`, 'count', count)
  }
  const week = data.current_week
  if (week) {
    add('current_week', week.period, 'boundaries', 'week_start', week.week_start)
    add('current_week', week.period, 'boundaries', 'week_end', week.week_end)
    flatten('current_week_throughput', week.period, 'combined', week.throughput)
    flatten('current_week_outcomes', week.period, 'combined', week.outcomes)
    for (const name of ANALYTICS_COMPLEXITIES) flatten('current_week_cost', week.period, name, week.cost_by_complexity.groups[name])
    flatten('current_week_intervention', week.period, 'combined', week.intervention)
    flatten('current_week_rounds', week.period, 'combined', week.rounds)
    for (const [round, count] of Object.entries(week.rounds.distribution)) add('current_week_rounds', week.period, `round:${round}`, 'count', count)
  }
  return rows
}

function analyticsCsv(data) {
  const header = ['source', 'section', 'period', 'group', 'metric', 'value']
  const records = analyticsCsvRows(data).map((row) => header.map((key) => row[key]))
  return [header, ...records].map((row) => row.map(analyticsCsvCell).join(',')).join('\r\n') + '\r\n'
}

function downloadAnalytics(format) {
  if (!analyticsState) return
  const json = format === 'json'
  const content = json ? JSON.stringify(analyticsState, null, 2) + '\n' : analyticsCsv(analyticsState)
  const blob = new Blob([content], { type: json ? 'application/json' : 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  const stamp = (analyticsState.generated_at || 'no-data').replace(/:/g, '-')
  link.href = url
  link.download = `factory-analytics-${stamp}.${format}`
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

function initAnalytics() {
  document.getElementById('analytics-reload').addEventListener('click', refreshAnalytics)
  document.getElementById('analytics-export-json').addEventListener('click', () => downloadAnalytics('json'))
  document.getElementById('analytics-export-csv').addEventListener('click', () => downloadAnalytics('csv'))
  return refreshAnalytics()
}
