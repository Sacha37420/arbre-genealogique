import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { ouvrir, surveiller, unique } from './outils';
import { GEDCOM, carte, cartes, creerArbre, fermerFiche, importerGedcom, liens, ligneFiche, modifier, ouvrirFiche, proche, unions } from './arbre';

test('un fichier GEDCOM importé donne les personnes, les dates et les liens exacts, et se réexporte sans perte', async ({ page }) => {
  const veille = surveiller(page);
  const nom = unique('Import');
  await ouvrir(page);
  await creerArbre(page, nom);

  // Un fichier vide est refusé, l'arbre reste vide.
  await importerGedcom(page, '');
  await expect(page.locator('.banner.error')).toContainText('Aucun contenu GEDCOM reçu.');
  await expect(page.getByRole('heading', { name: `${nom} est vide` })).toBeVisible();

  await importerGedcom(page, GEDCOM);
  await expect(cartes(page)).toHaveCount(4);
  await page.reload();
  await expect(cartes(page)).toHaveCount(4);
  await expect(carte(page, 'Jean')).toContainText('★ 12/01/1875');
  await expect(carte(page, 'Jean')).toContainText('† 03/06/1940');
  // Une date incertaine reste incertaine.
  await expect(carte(page, 'Pierre')).toContainText('★ vers 1850');
  await expect(carte(page, 'Marie')).toContainText('★ entre 1878 et 1880');
  await expect(unions(page)).toHaveCount(2);
  await expect(page.getByTitle('Mariage : 3 JUN 1900')).toHaveCount(1);
  await expect(liens(page)).toHaveCount(5);

  await ouvrirFiche(page, 'Jean');
  await expect(ligneFiche(page, 'Profession')).toHaveText('Charpentier');
  await expect(ligneFiche(page, 'Lieu de naissance')).toHaveText('Nantes');
  const editeur = await modifier(page);
  await expect(proche(editeur, 'Père', 'Pierre Dupont')).toBeVisible();
  await expect(proche(editeur, 'Conjoint·e', 'Marie Leroux')).toBeVisible();
  await expect(proche(editeur, 'Enfant', 'Louise Dupont')).toBeVisible();

  await fermerFiche(page);
  const attendu = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Exporter GEDCOM' }).click();
  const fichier = await attendu;
  expect(fichier.suggestedFilename()).toMatch(/\.ged$/);
  const blocs = (await readFile(await fichier.path(), 'utf8')).split(/\r?\n(?=0 )/);
  const bloc = (debut: string) => blocs.find((b) => b.startsWith(debut))?.split(/\r?\n/) ?? [];
  expect(blocs.filter((b) => / INDI(\r?\n|$)/.test(b))).toHaveLength(4);
  expect(bloc('0 @I1@ INDI')).toEqual(expect.arrayContaining([
    '1 NAME Jean /Dupont/', '1 SEX M', '2 DATE 12 JAN 1875', '2 PLAC Nantes', '2 DATE 3 JUN 1940', '1 OCCU Charpentier',
  ]));
  expect(bloc('0 @I4@ INDI')).toContain('2 DATE ABT 1850');
  expect(bloc('0 @F1@ FAM')).toEqual(expect.arrayContaining(['1 HUSB @I1@', '1 WIFE @I2@', '1 CHIL @I3@', '2 DATE 3 JUN 1900']));
  expect(bloc('0 @F2@ FAM')).toEqual(expect.arrayContaining(['1 HUSB @I4@', '1 CHIL @I1@']));
  veille.verifier();
});
