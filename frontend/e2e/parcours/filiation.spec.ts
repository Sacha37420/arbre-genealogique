import { expect, test } from '@playwright/test';
import { ouvrir, surveiller, unique } from './outils';
import {
  GEDCOM, ajouterPersonne, carte, cartes, creerArbre, importerGedcom, liens, ligneFiche, modifier, ouvrirFiche, proche, unions,
} from './arbre';

test('on crée son arbre et une personne, puis ses parents et son enfant : la filiation se lit des deux côtés', async ({ page }) => {
  const veille = surveiller(page);
  await ouvrir(page);
  await creerArbre(page, unique('Famille Morel'));
  await ajouterPersonne(page, 'Camille Morel');

  await ouvrirFiche(page, 'Camille');
  let editeur = await modifier(page);
  const ajout = editeur.locator('.add-form');
  const ajouter = async (bouton: string, prenom: string, nom: string, sexe: string) => {
    await editeur.getByRole('button', { name: bouton, exact: true }).click();
    await ajout.getByPlaceholder('Prénom').fill(prenom);
    await ajout.getByPlaceholder('Nom', { exact: true }).fill(nom);
    await ajout.locator('select.narrow').selectOption({ label: sexe });
    await ajout.getByRole('button', { name: 'Ajouter', exact: true }).click();
    await expect(ajout).toHaveCount(0);
  };

  // Un parent sans nom est refusé, et rien n'est créé.
  await editeur.getByRole('button', { name: '+ Parent', exact: true }).click();
  await ajout.getByRole('button', { name: 'Ajouter', exact: true }).click();
  await expect(editeur.getByText('Choisissez une personne existante ou saisissez un nom.')).toBeVisible();
  await ajout.getByRole('button', { name: 'Annuler' }).click();
  await expect(cartes(page)).toHaveCount(1);

  await ajouter('+ Parent', 'Jean', 'Morel', 'Masculin');
  await expect(proche(editeur, 'Père', 'Jean Morel')).toBeVisible();
  await ajouter('+ Parent', 'Anne', 'Petit', 'Féminin');
  await expect(proche(editeur, 'Mère', 'Anne Petit')).toBeVisible();
  await ajouter('+ Enfant', 'Lucie', 'Morel', 'Féminin');
  await expect(proche(editeur, 'Enfant', 'Lucie Morel')).toBeVisible();

  await page.reload();
  for (const prenom of ['Camille', 'Jean', 'Anne', 'Lucie']) await expect(carte(page, prenom)).toBeVisible();
  await expect(cartes(page)).toHaveCount(4);
  await expect(unions(page)).toHaveCount(2);
  // Deux parents et Camille à la première union ; Camille et Lucie à la seconde.
  await expect(liens(page)).toHaveCount(5);

  // Vu du père : Anne est devenue sa conjointe et Camille son enfant.
  await ouvrirFiche(page, 'Jean');
  editeur = await modifier(page);
  await expect(proche(editeur, 'Conjoint·e', 'Anne Petit')).toBeVisible();
  await expect(proche(editeur, 'Enfant', 'Camille Morel')).toBeVisible();
  await expect(editeur.locator('.person-row')).toHaveCount(2);
  veille.verifier();
});

test('une naissance et un décès saisis s’affichent sur la carte et la frise, avec l’âge au décès', async ({ page }) => {
  const veille = surveiller(page);
  await ouvrir(page);
  await creerArbre(page, unique('Famille Garnier'));
  await ajouterPersonne(page, 'Rose Garnier');
  await ouvrirFiche(page, 'Rose');
  const editeur = await modifier(page);

  const saisir = async (rang: number, type: string, date: string, lieu: string) => {
    await editeur.getByRole('button', { name: '+ Ajouter', exact: true }).click();
    const evenement = editeur.locator('.event').nth(rang);
    await evenement.locator('select.type').selectOption({ label: type });
    await evenement.getByPlaceholder('12 JAN 1875').fill(date);
    await evenement.getByPlaceholder('Lieu').fill(lieu);
  };
  await saisir(0, 'Naissance', '14 JUL 1901', 'Lorient');
  await saisir(1, 'Décès', 'ABT 1980', 'Vannes');
  await editeur.getByRole('button', { name: 'Enregistrer', exact: true }).click();
  await expect(editeur).toHaveCount(0);

  await page.reload();
  await expect(carte(page, 'Rose')).toContainText('★ 14/07/1901');
  await expect(carte(page, 'Rose')).toContainText('† vers 1980');
  const fiche = await ouvrirFiche(page, 'Rose');
  await expect(ligneFiche(page, 'Lieu de naissance')).toHaveText('Lorient');
  await expect(ligneFiche(page, 'Lieu de décès')).toHaveText('Vannes');
  await expect(ligneFiche(page, 'Âge')).toHaveText('79 ans (au décès)');
  await fiche.getByTitle('Naissance — 14/07/1901').click();
  await expect(fiche.locator('app-timeline .detail')).toContainText('Lorient');
  veille.verifier();
});

test('supprimer une personne demande confirmation et laisse ses proches reliés entre eux', async ({ page }) => {
  const veille = surveiller(page);
  await ouvrir(page);
  await creerArbre(page, unique('Famille Dupont'));
  await importerGedcom(page, GEDCOM);
  await expect(cartes(page)).toHaveCount(4);

  await ouvrirFiche(page, 'Jean');
  const editeur = await modifier(page);
  const supprimer = editeur.getByRole('button', { name: 'Supprimer la personne' });
  let question = '';
  page.once('dialog', (boite) => { question = boite.message(); return boite.dismiss(); });
  await supprimer.click();
  expect(question).toContain('Supprimer définitivement Jean Dupont ?');
  await expect(supprimer).toBeEnabled();
  await expect(carte(page, 'Jean')).toBeVisible();

  page.once('dialog', (boite) => boite.accept());
  await supprimer.click();
  await expect(carte(page, 'Jean')).toHaveCount(0);

  await page.reload();
  for (const prenom of ['Marie', 'Louise', 'Pierre']) await expect(carte(page, prenom)).toBeVisible();
  await expect(cartes(page)).toHaveCount(3);
  // Marie reste la mère de Louise ; l'union de Pierre, qui ne relie plus personne, disparaît.
  await expect(unions(page)).toHaveCount(1);
  await expect(liens(page)).toHaveCount(2);
  veille.verifier();
});
