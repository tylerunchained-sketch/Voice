"use strict";

class Clock {
  time = 0;
  jobs = new Set();
  now = () => this.time;
  after = (ms, callback) => {
    const job = { time: this.time + ms, callback };
    this.jobs.add(job);
    return job;
  };
  cancel = (job) => this.jobs.delete(job);
  advance(ms) {
    const end = this.time + ms;
    while (this.jobs.size) {
      const job = [...this.jobs].sort((a, b) => a.time - b.time)[0];
      if (job.time > end) break;
      this.time = job.time;
      this.jobs.delete(job);
      job.callback();
    }
    this.time = end;
  }
}

module.exports = { Clock };
