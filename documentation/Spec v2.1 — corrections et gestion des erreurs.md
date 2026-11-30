# Spec v2.1 — corrections et gestion des erreurs

Nov 26, 2026 · @Alexis

La v2.1 est une mise à jour dédiée à la robustesse : elle corrige les failles relevées dans la revue de la [Spec v2 — tri qui apprend de mes corrections](Spec%20v2%20%E2%80%94%20tri%20qui%20apprend%20de%20mes%20corrections.md) et ajoute la gestion des erreurs. Le programme doit tourner seul, sans qu'Alexis intervienne ; chaque erreur doit être soit réglée automatiquement, soit signalée.

**Ordre de lecture.** La v2.1 complète la v2. En cas de conflit entre les deux, la v2.1 l'emporte : par exemple, retirer ✉️ To Reply ou 🤔 To Review n'est pas toujours un refus (corrections 3 et 11).

**Calendrier.** La v2.1 est livrée avant la v2, sauf les corrections 10 (quarantaine) et 11 (To Review), qui dépendent de l'apprentissage et sont livrées avec la v2. La suppression des corrections au-delà de 50 Mo (fin de la correction 6) dépend des seuils appris : elle est aussi livrée avec la v2.

## Corrections

Onze corrections validées, à appliquer telles quelles.

### 1. L'intention avant l'écriture dans Gmail

Le programme repère les corrections d'Alexis en comparant Gmail avec ce qu'il croit avoir posé. S'il plante entre l'écriture dans Gmail et l'écriture en base, il prendrait son propre geste pour une correction.

- Avant chaque écriture dans Gmail, le programme enregistre son intention en base (« poser X sur ce mail », « retirer Y »).
- Une fois Gmail mis à jour, il marque l'intention comme confirmée.
- Au démarrage, chaque intention non confirmée est vérifiée dans Gmail et la base est remise d'accord. Elle ne compte jamais comme une correction.

### 2. Labels supprimés ou renommés dans Gmail

Le programme travaille avec l'identifiant Gmail de chaque label, jamais avec son nom.

- **Label supprimé dans Gmail** (Settings › Labels › remove) : le programme le recrée et repose ses labels. La disparition n'est pas comptée comme des refus.
- **Label renommé dans Gmail** : le programme lui redonne le nom de `labels.yaml`, qui reste la référence.
- Chaque cas est écrit dans le journal.

### 3. ✉️ To Reply

- Retirer To Reply n'est un refus que si Alexis n'a rien envoyé dans le fil depuis ce mail. Sinon, c'est simplement « répondu », sans effet sur l'apprentissage.
- Dès qu'il voit une réponse d'Alexis dans le fil, le programme retire lui-même To Reply. Ce retrait n'est pas une correction.
- To Reply n'est jamais posé sur un mail reçu il y a plus de 14 jours (réglable : `reply_max_age_days`), même quand un seuil appris s'applique aux anciens mails.
- Un mail qui a reçu To Reply quand il était récent le garde, quel que soit son âge ensuite : un recalcul de seuil ne le retire jamais. Seuls Alexis ou une réponse détectée l'enlèvent.
- `mailsort labels clear-to-reply --confirm` retire tous les To Reply posés par le programme (pas ceux posés à la main), sans compter de correction. Utilisée une fois le 30/11 pour enlever ceux des premiers passages, posés sur de vieux mails.
- To Reply ne protège pas de 🗑️ Deletable : un mail qui demande une action porte les deux, et Alexis le supprime une fois l'action faite.

### 4. Mes propres adresses

Les adresses d'Alexis viennent de `MAILSORT_USER_EMAILS` (dans `.env`, jamais dans le dépôt, qui est public), plus l'adresse du compte Gmail, ajoutée automatiquement. **À faire : y mettre toutes ses adresses, dont son adresse principale**, sur le VPS comme sur le Mac.

- Les mails envoyés depuis une de ces adresses ne sont jamais triés ni appris, ni envoyés à Jev.
- La comparaison ignore les majuscules ; pour `gmail.com`, elle ignore aussi les points et ce qui suit un `+`.
- Les labels déjà posés par le programme sur ces mails avant la v2.1 restent en place : le programme n'y touche plus.
- En vue conversation, un geste sur un fil s'applique à tous ses mails : chaque mail d'un autre expéditeur compte pour son propre expéditeur, les mails d'Alexis sont ignorés.

### 5. Un geste annulé ne compte pas

Sur un même mail et un même label, un ajout puis un retrait, ou un retrait puis un ajout, s'annulent. La correction est effacée, le label n'est plus verrouillé, et le programme fait comme si Alexis n'y avait jamais touché. Les seuils concernés sont recalculés.

### 6. Texte des mails corrigés gardé en base

Gmail vide la corbeille au bout de 30 jours, donc les mails supprimés ne peuvent plus être réévalués par Jev ni lus par Claude. Le programme garde donc en base le texte nettoyé (celui envoyé à Jev) des mails corrigés.

- **Pas de limite en nombre.** Le texte de chaque mail corrigé est gardé, compressé : environ 2 Ko par mail en moyenne, soit environ 20 Mo pour 10 000 corrections.
- Le texte sert à réévaluer un mail disparu de Gmail, à recalculer son profil de types et à construire les dossiers Claude.
- Il est effacé quand la correction est annulée.
- La page de confidentialité publique doit le mentionner.

**Au-delà de 50 Mo** (place prise par les corrections, texte compris ; réglable : `limits.corrections_max_mb`), le programme supprime des corrections à chaque passage, en partant de la plus ancienne, jusqu'à repasser sous la limite. Il saute toute correction qui sert encore :

- elle **fixe un seuil appris** : c'est la note acceptée la plus basse ou la note refusée la plus haute de son expéditeur et de son label, et le seuil changerait sans elle ;
- pour un type, elle est **la correction la plus récente parmi des mails proches** : c'est celle que l'étape 1 copie, les plus anciennes du même groupe ne servent plus.

Si toutes les corrections servent encore, la plus ancienne est supprimée quand même, et le journal le signale. Une correction supprimée laisse son verrou : si le mail existe encore, le programme ne touche toujours pas à ce label.

**Correction sans texte** (mail disparu avant la v2) : elle compte avec sa dernière note jusqu'à la prochaine nouvelle notation de son label. Ensuite, elle reste dans l'historique mais ne sert plus aux seuils, à l'étape 1 ni aux dossiers Claude.

### 7. Plafonds de coût

Nouvelle section de `labels.yaml` :

```yaml
limits:
  jev_mails_per_pass: 2000            # au-delà, le reste attend le passage suivant
  claude_dossier_max_mails: 40        # mails envoyés à Claude par dossier
  claude_dossier_max_tokens_per_mail: 1500
  jev_monthly_budget_usd: 5           # mois calendaire, heure de Paris
  claude_monthly_budget_usd: 10
  new_mails_hard_cap_multiplier: 3    # les nouveaux mails ne s'arrêtent qu'à 3 × le budget Jev
```

- **Plafond par passage atteint** : le travail restant est reporté au passage suivant.
- **Deux niveaux de priorité pour le budget du mois :**
  1. **Les nouveaux mails passent toujours en premier.** Ils ne s'arrêtent qu'à 3 fois le budget Jev (15 $), un plafond de sécurité contre un emballement, par exemple un bug qui renverrait les mêmes mails en boucle. Au-delà, ils restent « en attente » jusqu'au mois suivant.
  2. **Le travail de fond** (nouvelles notations, vérifications, dossiers Claude) s'arrête dès que le budget est atteint, et reprend le mois suivant là où il en était.
- Chaque budget atteint est signalé (section Gestion des erreurs).
- Le journal affiche la dépense du mois à chaque passage.
- **Coût habituel estimé** (environ 1 000 mails, 30 nouveaux par jour) : 1 à 2 $ par mois pour Jev, moins de 1 $ pour Claude (environ 0,15 $ par dossier).
- En plus : une limite de dépense directement dans la Claude Console (page des limites dans les réglages, chemin exact à vérifier).

### 8. Exploitation du VPS

- **Timer systemd à l'heure de Paris**, heures d'été et d'hiver comprises : `OnCalendar=*-*-* 08:30:00 Europe/Paris` (une ligne par heure : 8h30, 12h30, 18h). `Persistent=true` rattrape un passage manqué pendant que le VPS était éteint.
- **`.env`** (`/srv/mailsort/.env`) : droits 640, groupe `docker`. Le conteneur ne le lit jamais : c'est `docker compose` qui le lit, lancé par le compte `deploy` (timer) et par Alexis (commande `site`). Les deux doivent donc pouvoir le lire, et personne d'autre.
- **Un seul verrou** : chaque commande `mailsort` qui écrit (passage, nouveau tri, évaluation, suppression de labels, libération de quarantaine…) prend le même verrou que le timer, pour ne jamais tourner en même temps qu'un passage. Les commandes qui ne font que lire (`status`, `corrections`, `learned thresholds`, `learned notes`) ne le prennent pas : une lecture SQLite est sans danger, et elles marchent ainsi pendant un passage.
- **Rotation du journal par le programme** (il vit dans le conteneur, où `logrotate` n'a pas accès) : un fichier par semaine, compressé, supprimé après 26 semaines (6 mois). Elle doit marcher même si le programme ne tourne que quelques secondes, 3 fois par jour. Environ 1 à 2 Mo au total. Ce qui doit durer (corrections, seuils, versions, dossiers Claude) est en base, jamais seulement dans le journal.
- **Sauvegarde avant chaque déploiement** : `mailsort db backup` fait une sauvegarde SQLite à chaud dans `/data/backups/`, vérifie son intégrité et garde les 10 plus récentes. Elle est lancée par `vps-deploy` à travers le service `migrate` de `compose.yml` (profil `tools`), avant l'adoption de la nouvelle version ; si elle échoue, la version n'est pas adoptée. Elle ne prend pas le verrou et ne change jamais la structure de la base, même d'une version plus récente.
- **Changement de structure de la base** : fait au premier passage de la nouvelle version, après une sauvegarde nommée d'après l'ancienne version. Ainsi, une version refusée par sa vérification ne laisse jamais une base que la version en place ne saurait plus lire.
- Pas de copie de sauvegarde hors du VPS pour l'instant.

### 9. Lecture de Gmail : comparer deux photos

À chaque passage, le programme compare une photo de Gmail avec la photo que la base a gardée à la fin du passage précédent. Seul l'état final compte : un geste fait puis défait entre deux passages n'est jamais vu.

| Photo Gmail (prise maintenant) | Photo de la base (passage précédent) |
| --- | --- |
| Tous les mails | Les mails déjà traités |
| Pour chaque label du programme, les mails qui le portent | Les labels posés par le programme (intentions confirmées) et les labels verrouillés |
| La corbeille | Les mails à la corbeille au passage précédent |
| Le spam | Rien : le spam est ignoré |
| Les mails envoyés, avec leur conversation | Les conversations où Alexis avait déjà répondu |

La photo Gmail ne contient que des identifiants de mails, demandés par listes (`messages.list`, 500 identifiants par appel, 5 unités de quota). Le statut d'un mail se déduit des listes où il apparaît.

| Différence | Sens | Effet |
| --- | --- | --- |
| Mail dans Gmail, inconnu de la base | Nouveau mail | Lu en entier, envoyé à Jev |
| Label présent dans Gmail sur un mail déjà traité, non posé par le programme | Alexis l'a ajouté | Acceptation |
| Label posé par le programme, absent de Gmail | Alexis l'a retiré | Refus |
| Mail passé dans la corbeille | Alexis l'a supprimé | Acceptation de Deletable, si les conditions sont remplies |
| Mail sorti de la corbeille | Alexis l'a restauré | Correction de la corbeille annulée |
| Mail connu, introuvable partout | Supprimé définitivement | Rien : ses corrections restent |
| Réponse d'Alexis dans une conversation avec ✉️ To Reply | Il a répondu | To Reply retiré par le programme |

- **Contenu complet** (`messages.get`) demandé seulement pour un nouveau mail, ou pour une nouvelle notation par Jev. Jamais pour un mail corrigé : son texte est en base.
- **Coût** : environ 100 unités par passage pour 1 000 mails, 300 pour 10 000, pour un quota de 6 000 unités par minute et par utilisateur.
- **Pas d'historique Gmail** : il n'apporterait que l'ordre et l'heure des gestes, inutiles ici, et il peut expirer. Cette méthode se répare seule : après un VPS éteint ou un passage interrompu, la photo suivante retrouve tout.

### 10. Corrections en masse : quarantaine

Un geste sur des dizaines de mails d'un coup (ménage dans un label, filtre Gmail appliqué aux anciens mails, fausse manipulation) ne veut pas dire que chaque mail était mal trié.

- Au-delà de **50 corrections sur un même label en un seul passage** (réglable : `learning.mass_correction_threshold`), toutes les corrections de ce passage sur ce label sont mises en **quarantaine**.
- Une correction en quarantaine reste sur le mail et reste verrouillée : le programme ne défait jamais ce qu'Alexis a fait. Mais elle ne crée aucun seuil appris, ne sert ni au mail corrigé le plus proche ni aux dossiers Claude.
- Alexis est prévenu (section Gestion des erreurs) : label, nombre de corrections, passage.
- `mailsort corrections release` libère une quarantaine si c'étaient de vraies corrections : elles sont alors apprises normalement.
- Les suppressions gardent leur propre règle et ne comptent pas dans ce seuil de 50 : au-delà de 100 par passage, les suivantes sont ignorées (spec v2).

### 11. 🤔 To Review

To Review veut dire « le programme n'a rien trouvé, regarde-le » : aucun type, aucun domaine, pas Deletable.

| Geste d'Alexis | Sens | Effet |
| --- | --- | --- |
| Ajoute un label à un mail en To Review | « C'est ça » | Acceptation de ce label. Le programme retire lui-même To Review, puisque le mail a un label ; ce retrait n'est pas une correction |
| Supprime un mail en To Review | « Inutile » | Acceptation de Deletable, avec les règles habituelles |
| Pose lui-même To Review sur un mail déjà trié | « J'ai un doute » | To Review gardé, jamais retiré par le programme, rien n'est appris |
| Retire To Review sans rien ajouter | « Vu, aucun label » | Voir ci-dessous |

**« Vu, aucun label » est appris pour les mails qui ressemblent.**

- Sur ce mail, To Review n'est plus jamais reposé.
- Un nouveau mail du même domaine (la même adresse pour une messagerie grand public), dont le profil de types est proche (distance au plus de 0,15) d'un mail « vu », reçoit la même décision : aucun label, et pas de To Review. C'est le mécanisme du mail corrigé le plus proche ; le mail « vu » le plus récent l'emporte.
- Ce n'est un refus d'aucun label : les seuils ne bougent pas.
- Le journal indique chaque mail laissé hors de To Review à cause d'un « vu » précédent.
- Si Alexis ajoute ensuite un label à un mail ainsi laissé de côté, c'est une acceptation normale, et ce mail devient la référence la plus récente pour les mails qui lui ressemblent.

## Gestion des erreurs

Règle générale : une panne ne bloque jamais tout le tri, et une panne n'est jamais confondue avec un résultat. Alexis est prévenu par le système commun à tout le VPS, décrit dans la [Spec — Surveillance du VPS](Spec%20%E2%80%94%20Surveillance%20du%20VPS.md) : mailsort n'a pas de système d'alerte propre, il écrit ses événements dans son dossier de dépôt (section « Brancher mailsort » ci-dessous).

### Jev en panne

- Un mail que Jev n'a pas pu noter reste « en attente » et sera réessayé au passage suivant.
- Il n'est **jamais** mis en 🤔 To Review : To Review veut dire « rien ne correspond », pas « pas de réponse ».
- Une réponse mal formée (option manquante, probabilités qui ne font pas 1) compte comme une panne.
- Le passage reste réussi : les mails en attente seront notés plus tard. Après 3 passages d'affilée avec des échecs et aucun appel réussi, l'alerte `jev-down` part.

### Claude en panne

- Erreur, délai dépassé ou réponse illisible : le dossier reste dans la file d'attente et sera retenté au passage suivant.
- Le tri continue normalement pendant ce temps.

### Modèles et échecs répétés

- Les noms des modèles (Jev et `claude-sonnet-5-5`) sont dans la config, pour en changer quand un modèle est retiré.
- Après 3 échecs d'affilée d'un même service, une alerte part.

### Configuration invalide après un déploiement

YAML cassé, valeur impossible (`learning.min` plus grand que `learning.max`), label sans description…

- Le programme garde la dernière configuration valide et continue de trier avec elle. Il en copie une à chaque chargement réussi dans `/data`, et ne la reprend que si elle reste valide pour la version en place du programme.
- Il signale l'erreur, avec le fichier et la ligne en cause.
- Sans configuration de secours utilisable, le passage s'arrête avec le code 4.
- En pratique, `labels.yaml` est déjà vérifié au déploiement (service `check` lancé par `vps-deploy`) : une version dont le fichier est invalide n'est jamais adoptée, et l'échec se voit dans GitHub Actions. Ce cas ne vient donc presque que d'un réglage de `.env`.

### Accès à Gmail perdu

L'app Google Cloud est publiée en production depuis le 26 novembre 2026 : le jeton n'expire plus au bout de 7 jours. Il peut encore être révoqué, par exemple quand Alexis change son mot de passe Google.

- Le passage s'arrête proprement, sans rien modifier, et l'erreur est signalée.
- La reconnexion se fait sur le Mac, car `mailsort auth` ouvre un navigateur, que le VPS n'a pas : `mailsort auth` sur le Mac, puis copie de `token.json` dans `/srv/mailsort/data/` sur le VPS (propriétaire 10001, droits 600). Environ une minute. La procédure exacte est dans le README.

### Accès à Jev refusé

Clé TypeSafe refusée ou crédit épuisé (réponse 401, 403 ou 402).

- Le passage s'arrête proprement, sans rien modifier, et l'erreur est signalée.
- Il reprend tout seul au premier passage qui obtient une réponse de Jev.

### Commandes ajoutées

| Commande | Effet |
| --- | --- |
| `mailsort status` | Dernier passage réussi, file d'attente Claude, erreurs récentes, état de l'accès Gmail, dépense du mois, mails en attente, place prise par les corrections et par les sauvegardes, date de la dernière sauvegarde. Ne prend pas le verrou et ne se connecte pas à Gmail |
| `mailsort auth` | Reconnecte le compte Gmail (sur le Mac, voir « Accès à Gmail perdu ») |
| `mailsort db backup` | Sauvegarde la base dans `/data/backups/` (10 gardées) ; lancée avant chaque déploiement |

### Brancher mailsort à la surveillance du VPS

mailsort est une application Docker : il suit le contrat de la Spec — Surveillance du VPS par son **dossier de dépôt** (source : `mailsort`).

- **Dossier de dépôt** : `/var/spool/vps-monitor/mailsort` sur le VPS, monté sur `/monitor` dans le conteneur ; le programme le trouve par la variable `MAILSORT_MONITOR_DIR`. Sans cette variable, ou si le dossier n'existe pas (sur le Mac par exemple), il n'écrit rien.
- **Écriture** : un fichier JSON par geste (format v1 de la Spec — Surveillance du VPS), écrit de façon atomique dans le dossier lui-même (le reste du conteneur est en lecture seule). Une erreur d'écriture n'arrête jamais le programme : elle est écrite dans son journal.
- **Battement** : à la fin de chaque vrai passage réussi, et seulement là, avec sa durée. Jamais pour un passage à blanc ni pour une autre commande.
- **Passage réussi** : Gmail lu, base mise à jour, labels posés. Un mail que Jev n'a pas pu noter n'empêche pas la réussite : il attend, et `jev-down` s'en charge.
- **Code de sortie** :

| Code | Sens |
| --- | --- |
| 0 | Passage réussi |
| 1 | Accès refusé (Gmail ou Jev) |
| 2 | Passage interrompu (arrêt demandé, délai dépassé) |
| 3 | Stockage : base illisible ou disque plein |
| 4 | Configuration inutilisable, sans configuration de secours |

- **Surveillance par le gardien** : `jobs` avec le service `mailsort.service`, passages prévus à `08:30`, `12:30` et `18:00`, délai de grâce de 30 minutes, dossier de dépôt pour l'UID 10001. Un passage manqué ou planté est détecté par le gardien, pas par mailsort.

| Événement | Clé | Niveau | Résolution | Action indiquée dans le message |
| --- | --- | --- | --- | --- |
| Accès Gmail perdu | `gmail-auth` | urgent | Au prochain passage réussi (`until_success`) | `mailsort auth` sur le Mac, puis copier `token.json` sur le VPS (README) |
| Accès Jev refusé (clé refusée, crédit épuisé) | `jev-auth` | urgent | Au prochain passage réussi (`until_success`) | Vérifier la clé ou le crédit dans la console TypeSafe |
| Plafond de sécurité des nouveaux mails atteint (15 $) | `jev-hard-cap` | urgent | Au début du mois suivant | Vérifier le journal : emballement probable |
| Base illisible ou disque plein | `storage` | urgent | Au prochain passage réussi | Voir le journal de mailsort |
| Jev en panne 3 passages d'affilée | `jev-down` | important | Dès que Jev répond de nouveau | Aucune : les mails attendent et seront triés |
| Claude en panne 3 fois d'affilée | `claude-down` | important | Dès qu'un appel à Claude réussit | Aucune : les dossiers attendent |
| Configuration invalide | `config` | important | Dès qu'une configuration valide est chargée | Corriger le fichier et la ligne indiqués |
| Budget Jev atteint (travail de fond) | `jev-budget` | important | Au début du mois suivant | Aucune, ou relever le budget |
| Budget Claude atteint | `claude-budget` | important | Au début du mois suivant | Aucune, ou relever le budget |
| Corrections en masse en quarantaine | `quarantine:<label>` | important | Quand la quarantaine est libérée, ou au bout de 7 jours | `mailsort corrections release` si c'étaient de vraies corrections |

**Pas de résumé.** La surveillance ne prévient que des pannes : mailsort n'envoie ni résumé ni information. Les chiffres (dernier passage, mails triés, corrections, dépense du mois) se lisent avec `mailsort status`.

## Questions ouvertes

- [x] **Système d'alertes** : tranché, système commun à tout le VPS (Spec — Surveillance du VPS) ; branchement de mailsort dans la section Gestion des erreurs.
- [x] **Corrections en masse** : tranché, quarantaine au-delà de 50 corrections sur un même label en un passage (correction 10).
- [x] **🤔 To Review** : tranché, « vu, aucun label » appris pour les mails qui ressemblent (correction 11).
- [x] **Corrections gardées en base** : tranché, sans limite en nombre, et suppression des corrections qui ne servent plus au-delà de 50 Mo (correction 6).
- [x] **Plafonds de coût** : tranché, 5 $ pour Jev et 10 $ pour Claude, avec priorité aux nouveaux mails (correction 7).
- [x] **Lecture de Gmail** : tranché, comparaison de deux photos (correction 9).
- [x] **Rotation des journaux** : tranché, un fichier par semaine gardé 6 mois, faite par le programme (correction 8).
- [x] **Branchement à la surveillance** : tranché, par le dossier de dépôt de mailsort (application Docker), pas par `notify`.
- [x] **Sauvegarde avant déploiement** : tranché, `mailsort db backup` lancé par le service `migrate`, 10 sauvegardes gardées (correction 8).
- [x] **Accès Jev refusé** : tranché, alerte `jev-auth` (urgent).
