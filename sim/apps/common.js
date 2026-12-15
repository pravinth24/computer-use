// Fixture apps report their state to the sim server so a scenario can check the outcome.
function report(app, state) {
  fetch('/state/' + app, {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(state)}).catch(() => {});
}
