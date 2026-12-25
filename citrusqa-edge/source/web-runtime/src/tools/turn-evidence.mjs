/** Project citations only when Pi uses the corresponding results in an answered model request. */
export class TurnEvidence {
  constructor({ suppliedCitations = [], pendingCalls = [] } = {}) {
    this.supplied = new Map(suppliedCitations.map((row) => [row.n, row]));
    this.pending = new Set(pendingCalls);
    this.request = [];
  }

  stage(toolCallId, rows) {
    if (rows.length) this.pending.add(toolCallId);
  }

  prepare(messages) {
    this.request = messages.filter((message) => message.role === "toolResult" && !message.isError &&
      this.pending.has(message.toolCallId) && Array.isArray(message.details?.citations));
  }

  acknowledge() {
    const changed = new Map();
    for (const message of this.request) {
      this.pending.delete(message.toolCallId);
      for (const row of message.details.citations) {
        if (!Number.isInteger(row?.n) || row.n < 1) continue;
        this.supplied.set(row.n, row);
        changed.set(row.n, row);
      }
    }
    this.request = [];
    return [...changed.values()];
  }

  snapshot() {
    return { suppliedCitations: [...this.supplied.values()], pendingCalls: [...this.pending] };
  }
}
