// Keep the invoice card at the same viewport position after adding a category reloads the page.
const cardPositionKey = 'review-card-position';

document.querySelector('main form').addEventListener('submit', event => {
  const card = event.submitter?.value.startsWith('add_category_') && event.submitter.closest('.review-card');
  try {
    if (card) {
      sessionStorage.setItem(cardPositionKey, JSON.stringify({ id: card.id, top: card.getBoundingClientRect().top }));
    } else {
      sessionStorage.removeItem(cardPositionKey);
    }
  } catch {}
});

function restoreCardPosition() {
  let saved = null;
  try {
    saved = JSON.parse(sessionStorage.getItem(cardPositionKey));
    sessionStorage.removeItem(cardPositionKey);
  } catch {}
  const card = (saved?.id && document.getElementById(saved.id))
    || document.getElementById(decodeURIComponent(location.hash.slice(1)));
  if (!card || !card.classList.contains('review-card')) return;
  if (saved?.id === card.id && Number.isFinite(saved.top)) {
    window.scrollTo(0, window.scrollY + card.getBoundingClientRect().top - saved.top);
  } else {
    card.scrollIntoView({ block: 'center' });
  }
}

if (document.readyState === 'complete') restoreCardPosition();
else window.addEventListener('load', restoreCardPosition, { once: true });
