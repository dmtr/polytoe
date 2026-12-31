async function join() {
  const token = new URLSearchParams(location.hash.slice(1)).get("token");
  history.replaceState(null, "", location.pathname);
  const status = document.getElementById("status");
  if (!token) {
    status.dataset.error = "";
    status.textContent = "Open the full private invitation link to join.";
    return;
  }
  status.textContent = "Joining…";
  try {
    const response = await fetch("/api/game/join", {
      method: "PUT",
      redirect: "error",
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok) throw new Error();
    const { letter, game_id } = await response.json();
    status.textContent = `Joined as seat ${letter}.`;
    const match = document.getElementById("match");
    match.href = `/game/${game_id}`;
    match.hidden = false;
  } catch {
    status.dataset.error = "";
    status.textContent = "Could not join. Check your invitation and reopen the original link.";
  }
}

join();
