// The host supplies authorized transport and a durable, target-scoped atomic journal.
// A send with unknown outcome stays reserved until its own receipt is recovered.
async function drain(host, target, budget = 120, position = {cursor:0}) {
  for (let tick = 0; tick < budget; tick++) {
    const jobs = await host.pending(target)
    if (!jobs.length) return "drained"
    const job = jobs[position.cursor % jobs.length]
    const inspect = async () => {
      const s = await host.inspect(target, job)
      if (s.binding !== job.binding || s.target !== target || s.paused)
        throw Error("binding changed or paused")
      return s
    }
    let state = await inspect()
    if (!state.reply && state.idle && !state.received && !job.reserved) {
      state = await inspect()
      if (state.idle && !state.received && !state.reply && await host.reserve(target, job)) {
        // Persist the reservation before the external call. Never replay on timeout.
        const receipt = await host.send(target, job)
        if (receipt?.deferred===true) {
          await host.wait()
          continue
        }
        if (receipt.threadId !== target || !receipt.turnId) throw Error("unknown receipt")
        await host.record(target, job, receipt.turnId)
        state = await inspect()
      }
    }
    if (state.reply && state.reply.mid === job.mid && state.reply.turnId &&
        (!job.turnId || job.turnId === state.reply.turnId)) {
      const confirmed = await inspect()
      if (confirmed.reply?.mid === job.mid && confirmed.reply.turnId === state.reply.turnId &&
          confirmed.reply.value === state.reply.value) {
        await host.deliver(target, job, state.reply)
        position.cursor = 0
        continue
      }
    }
    // A failed or delayed turn cannot consume the other messages' opportunities.
    // Advance only after the host confirms the target is idle.
    if (state.idle && (job.reserved || state.received)) position.cursor++
    await host.wait()
  }
  return "pending"
}
if (typeof module !== 'undefined') module.exports = drain
