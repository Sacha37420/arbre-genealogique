/** Aides propres à l'arbre généalogique. Aucune ne touche à la recherche chez les fournisseurs externes. */
import { expect, type Locator, type Page } from '@playwright/test';

/** Crée un arbre par l'écran (le nom est demandé par une boîte du navigateur) et attend qu'il soit affiché, vide. */
export async function creerArbre(page: Page, nom: string): Promise<void> {
  page.once('dialog', (boite) => boite.accept(nom));
  await page.getByRole('button', { name: '+ Arbre', exact: true }).click();
  await expect(page.getByRole('heading', { name: `${nom} est vide` })).toBeVisible();
}

export async function ajouterPersonne(page: Page, prenomNom: string): Promise<void> {
  await page.getByPlaceholder('Ajouter une personne (Prénom Nom)').fill(prenomNom);
  await page.getByRole('button', { name: 'Ajouter', exact: true }).click();
  await expect(carte(page, prenomNom.split(' ')[0])).toBeVisible();
}

export const cartes = (page: Page): Locator => page.locator('.canvas app-mini-card');
export const liens = (page: Page): Locator => page.locator('.canvas svg.edges g.edge');
export const unions = (page: Page): Locator => page.locator('.canvas').getByRole('button', { name: 'Union' });

/** La carte d'une personne dans l'arbre, par son prénom exact. */
export function carte(page: Page, prenom: string): Locator {
  return cartes(page).filter({ has: page.getByTitle(`Prénom : ${prenom}`, { exact: true }) });
}

/** Ouvre la grande carte d'une personne. */
export async function ouvrirFiche(page: Page, prenom: string): Promise<Locator> {
  await carte(page, prenom).click();
  const fiche = page.locator('aside.drawer app-full-card');
  await expect(ligneFiche(page, 'Prénom')).toHaveText(prenom);
  return fiche;
}

/** La valeur d'une ligne de la grande carte. */
export function ligneFiche(page: Page, libelle: string): Locator {
  return page.locator('app-full-card .identity .row').filter({ has: page.getByText(libelle, { exact: true }) }).locator('.value');
}

export async function modifier(page: Page): Promise<Locator> {
  await page.locator('app-full-card').getByRole('button', { name: 'Modifier', exact: true }).click();
  const editeur = page.locator('app-person-editor');
  await expect(editeur.getByRole('heading', { name: 'Relations' })).toBeVisible();
  return editeur;
}

/** Ferme l'éditeur puis la grande carte, comme l'utilisateur : ouverts, ils couvrent les actions de la barre d'outils. */
export async function fermerFiche(page: Page): Promise<void> {
  await page.locator('app-person-editor footer').getByRole('button', { name: 'Fermer', exact: true }).click();
  await page.locator('app-full-card').getByRole('button', { name: 'Fermer', exact: true }).click();
  await expect(page.locator('aside.drawer')).toHaveCount(0);
}

/** Un proche listé dans l'éditeur, avec son rôle exact. */
export function proche(editeur: Locator, role: string, nom: string): Locator {
  return editeur.locator('.person-row').filter({ hasText: nom }).locator('.role').getByText(role, { exact: true });
}

/** Une famille de trois personnes sur deux générations, plus un grand-père à la date approximative. */
export const GEDCOM = [
  '0 HEAD', '1 GEDC', '2 VERS 7.0',
  '0 @I1@ INDI', '1 NAME Jean /Dupont/', '1 SEX M',
  '1 BIRT', '2 DATE 12 JAN 1875', '2 PLAC Nantes', '1 DEAT', '2 DATE 3 JUN 1940', '1 OCCU Charpentier',
  '0 @I2@ INDI', '1 NAME Marie /Leroux/', '1 SEX F', '1 BIRT', '2 DATE BET 1878 AND 1880',
  '0 @I3@ INDI', '1 NAME Louise /Dupont/', '1 SEX F', '1 BIRT', '2 DATE 14 JUL 1901',
  '0 @I4@ INDI', '1 NAME Pierre /Dupont/', '1 SEX M', '1 BIRT', '2 DATE ABT 1850',
  '0 @F1@ FAM', '1 HUSB @I1@', '1 WIFE @I2@', '1 CHIL @I3@', '1 MARR', '2 DATE 3 JUN 1900',
  '0 @F2@ FAM', '1 HUSB @I4@', '1 CHIL @I1@',
  '0 TRLR',
].join('\r\n') + '\r\n';

export async function importerGedcom(page: Page, contenu: string): Promise<void> {
  await page.locator('input[type=file][accept*=".ged"]')
    .setInputFiles({ name: 'famille.ged', mimeType: 'text/plain', buffer: Buffer.from(contenu, 'utf8') });
}
