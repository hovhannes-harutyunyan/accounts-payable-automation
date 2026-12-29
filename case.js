const modal = document.querySelector('dialog');
const image = modal.querySelector('img');
document.querySelectorAll('a[href$=".png"]').forEach(link => {
  link.addEventListener('click', event => {
    if (!modal.showModal || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    image.src = link.href;
    image.alt = link.closest('figure')?.querySelector('img').alt || link.textContent;
    document.querySelector('#caption').textContent = image.alt;
    modal.showModal();
    modal.querySelector('.zoom').scrollTo(0, 0);
  });
});
document.querySelector('#close').onclick = () => modal.close();
modal.addEventListener('click', event => { if (event.target === modal) modal.close(); });
const links = [...document.querySelectorAll('nav a')];
function current() {
  const active = links.filter(link => document.querySelector(link.hash).getBoundingClientRect().top <= 150).pop() || links[0];
  links.forEach(link => link === active ? link.setAttribute('aria-current','location') : link.removeAttribute('aria-current'));
}
addEventListener('scroll', current, {passive:true});
current();
