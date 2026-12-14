# Zendure Totals

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Soutenir-FFDD00)](https://buymeacoffee.com/herbru01d)

Intégration Home Assistant pour centraliser les appareils Zendure exposés par [Zendure HA](https://github.com/Zendure/Zendure-HA). Licence MIT.

## Version 1.2.0 RC 3

- Totaux dynamiques de capacité, niveau de charge, énergie et puissance.
- Fiches et entités natives répliquées des SolarFlow et batteries ; les commandes existantes sont déléguées à Zendure HA.
- Connexion Cloud réutilisée ; pas de seconde connexion MQTT pour les mesures.
- Commandes HEMS optionnelles par connexion ponctuelle au compte Zendure (API non officielle, susceptible de changer). Une connexion peut déconnecter l'application mobile.
- Surveillance indicative des calibrages : elle avertit, mais ne garantit pas un calibrage séquentiel réel.

## Installation

Installer et configurer Zendure HA, puis ajouter ce dépôt dans HACS (intégration personnalisée) ou Marketplace. Ajouter Zendure Totals dans Paramètres > Appareils et services. La version candidate peut être sélectionnée explicitement dans HACS ; la dernière version stable reste disponible.

[Ouvrir dans Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=hebrru&repository=zendure_totals&category=integration)

## Recharge supervisée (expérimentale, désactivée par défaut)

Le moteur a été essayé sur une installation 6 kVA avec deux SolarFlow 2400 AC : montée de puissance, pause lors de la perte du 3CT et reprise observées. Le passage à tous les appareils, les coupures réseau prolongées, les changements soudains de charge et la compatibilité avec d'autres installations ne sont pas encore validés en réel. Le pilotage utilise des interfaces internes de Zendure HA 1.4.6 et les commandes HEMS non officielles. Il ne constitue pas un dispositif de protection électrique. Ne pas utiliser sans supervision ni protection électrique adaptée. Une perte du Cloud peut empêcher la confirmation de l'arrêt.

Pour un essai encadré, uniquement avec SolarFlow 2400 AC/AC+ en monophasé :

1. Configurer Zendure HA en Cloud, sans gestionnaire de puissance concurrent. Vérifier les protections électriques et la mesure de l'ensemble de la maison.
2. Installer le [package d'exemple](examples/zendure_recharge.yaml) dans Home Assistant si les packages YAML sont activés. Il définit les helpers et scripts génériques ; vérifier leurs identifiants avant de redémarrer. Ne pas écraser un package existant.
3. Dans les options de Zendure Totals, activer explicitement les commandes HEMS et renseigner le compte. L'état HEMS doit être confirmé pour chaque appareil. Ne jamais modifier les commandes manuelles concurrentes pendant une session.
4. Renseigner les quatre identifiants de capteurs réels : puissance nette 3CT (W, import positif), puissance active nette du compteur de référence (W/kW), tension (V) et courant (A). Les mesures doivent couvrir le même point de raccordement et être valides et fraîches. Choisir la puissance souscrite réelle. Activer ensuite seulement l'option recharge expérimentale.
5. Commencer par une cible basse sous surveillance ; vérifier les consignes, le soutirage et la restauration HEMS. Le moteur limite chaque appareil à 2 400 W maximum, conserve 1 200 VA de marge normale et vise un arrêt de sécurité à 600 VA de la limite. Il réduit les consignes quand la maison consomme davantage. Il met la recharge à zéro à la perte de mesure, puis tente une reprise pendant 60 s ; si les commandes ne sont pas confirmées, vérifier les appareils dans l'application et le journal.
6. Pour l'orage, relier une automatisation météo locale à l'helper `input_boolean.zendure_vigilance_externe` (ON en vigilance choisie, OFF quand elle cesse). Activer le mode automatique seulement après validation manuelle. L'automatisation ne traite qu'une fois chaque épisode d'alerte ; vérifier l'état après un échec.

Ne jamais retirer ou mettre à jour l'intégration pendant une recharge ou une restauration en attente. En cas d'anomalie, arrêter la session, vérifier physiquement la puissance et les réglages HEMS, puis consulter les journaux. Ne pas publier de diagnostic contenant identifiants, clés ou mots de passe.

## Assistance et soutien

[Signaler un problème](https://github.com/hebrru/zendure_totals/issues) — préciser les versions, sans données personnelles.

☕ [Buy Me a Coffee](https://buymeacoffee.com/herbru01d)

## Migration depuis les anciens capteurs Template

Zendure Totals ne modifie ni ne supprime les entités créées par une autre intégration. Pour réutiliser les anciens identifiants, sauvegardez votre configuration et vérifiez les automatisations et tableaux de bord concernés.

Supprimez manuellement les définitions Template concernées (YAML ou interface), rechargez l'intégration Template, puis retirez vous-même les éventuelles entrées orphelines du registre des entités. Faites cette opération avant d'ajouter Zendure Totals, ou renommez manuellement ses nouvelles entités une fois les anciens identifiants libérés.

Identifiants historiques concernés :

- `sensor.zendure_batterie_charge_totale`
- `sensor.zendure_puissance_entree_totale`
- `sensor.zendure_puissance_sortie_totale`
- `sensor.zendure_temps_restant_ui`

Cette migration est facultative : vous pouvez conserver vos capteurs Template et utiliser les nouveaux identifiants attribués par Home Assistant. La suppression ou le renommage d'une entité peut affecter ses réglages et son historique.
