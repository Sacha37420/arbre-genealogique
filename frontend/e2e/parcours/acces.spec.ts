import { expect, test, type Page } from '@playwright/test';
import { ouvrir, surveiller, unique } from './outils';
import { ajouterPersonne, creerArbre } from './arbre';

const API = process.env.ESSAI_API_URL!;

const lire = (page: Page, chemin: string, jeton?: string) => page.evaluate(async ({ url, jeton }) => {
  const r = await fetch(url, { headers: jeton ? { Authorization: jeton } : {} });
  return { statut: r.status, texte: await r.text() };
}, { url: `${API}api/${chemin}`, jeton });

test('un visiteur sans compte est envoyé à la connexion et ne lit rien d’un arbre privé', async ({ page, browser }) => {
  const veille = surveiller(page);
  await ouvrir(page);
  await creerArbre(page, unique('Famille privée'));
  // Le graphe demandé par la page donne l'arbre et le jeton de son propriétaire.
  const requete = page.waitForRequest((r) => /\/api\/trees\/\d+\/graph\//.test(r.url()) && r.method() === 'GET');
  await ajouterPersonne(page, 'Solange Secret');
  const graphe = await requete;
  const id = /\/trees\/(\d+)\//.exec(graphe.url())![1];
  const lectures = [`trees/${id}/`, `trees/${id}/graph/`, `trees/${id}/gedcom/`, 'individuals/'];

  // Le propriétaire lit bien ces adresses : le refus qui suit ne vient pas d'une adresse fausse.
  for (const chemin of lectures) expect((await lire(page, chemin, graphe.headers()['authorization'])).statut, chemin).toBe(200);
  expect((await lire(page, `trees/${id}/graph/`, graphe.headers()['authorization'])).texte).toContain('Secret');

  const contexte = await browser.newContext({ storageState: { cookies: [], origins: [] } });
  const visiteur = await contexte.newPage();
  await visiteur.goto(process.env.ESSAI_URL!);
  await expect(visiteur).toHaveURL(/\/auth\/realms\//);
  await visiteur.goto(`${API}api/me/`);
  for (const chemin of lectures) {
    const r = await lire(visiteur, chemin);
    expect([401, 403], `${chemin} → ${r.statut}`).toContain(r.statut);
    expect(r.texte).not.toContain('Secret');
  }
  await contexte.close();
  veille.verifier();
});
