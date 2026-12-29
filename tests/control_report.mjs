// Node test reporter for controls.py. Keep assertion errors separate from file and test crashes.
export default async function * report (source) {
  const result = { end: 'incomplete', ran: [], failed: [], skipped: [] }
  for await (const { type, data } of source) {
    if (type === 'test:summary' && !data.file && result.end === 'incomplete') result.end = 'normal'
    if (type !== 'test:pass' && type !== 'test:fail') continue
    if (data.skip !== undefined || data.todo !== undefined) {
      result.skipped.push(data.name)
      continue
    }
    const error = data.details.error
    if (type === 'test:fail') {
      if (error?.failureType !== 'subtestsFailed' && error?.cause?.code !== 'ERR_ASSERTION') {
        result.end = `crash: ${data.name}: ${error?.message}`
        continue
      }
      result.failed.push(data.name)
    }
    // With no test declarations, Node reports the file itself as a pass.
    if (result.ran.includes(data.name)) result.end = `duplicate test name: ${data.name}`
    if (data.name !== data.file) result.ran.push(data.name)
  }
  yield JSON.stringify(result)
}
