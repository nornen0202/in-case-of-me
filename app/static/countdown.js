// Adds "in 12 minutes" behind the time of the next check. The page is complete without it.
document.querySelectorAll("time[data-countdown]").forEach((time) => {
  const text = document.createElement("span");
  time.after(text);
  const show = () => {
    const minutes = Math.ceil((new Date(time.dateTime) - Date.now()) / 60000);
    text.textContent = minutes < 1 ? "" : minutes === 1 ? ", in a minute" : `, in ${minutes} minutes`;
  };
  show();
  setInterval(show, 20000);
});
