# Zendure Totals

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Soutenir-FFDD00)](https://buymeacoffee.com/herbru01d)

Zendure Totals est une intégration Home Assistant qui agrège les données des
appareils SolarFlow exposées par l’intégration `zendure_ha`. Elle calcule le niveau
de charge global, les puissances de charge et de décharge, la capacité totale et
l’énergie stockée. Les totaux suivent les appareils détectés dans Home Assistant.

## Installation

1. Installe et configure l’intégration [Zendure HA](https://github.com/Zendure/Zendure-HA).
2. Ajoute ce dépôt dans Home Assistant Marketplace ou dans HACS et installe
   **Zendure Totals**.
3. Dans **Paramètres → Appareils et services**, ajoute l’intégration
   **Zendure Totals**. Les capteurs sont regroupés sous l’appareil du même nom.

[Ouvrir Zendure Totals dans Marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=hebrru&repository=zendure_totals&category=integration)

## Assistance

Pour signaler un problème, ouvre un [ticket GitHub](https://github.com/hebrru/zendure_totals/issues).
Indique les versions de Home Assistant, de Zendure HA et de Zendure Totals.

## Soutenir le projet

[Buy Me a Coffee](https://buymeacoffee.com/herbru01d)

## Migration depuis les anciens capteurs Template

Zendure Totals ne modifie ni ne supprime les entités créées par une autre intégration. Pour réutiliser les anciens identifiants, sauvegardez votre configuration et vérifiez les automatisations et tableaux de bord concernés.

Supprimez manuellement les définitions Template concernées (YAML ou interface), rechargez l'intégration Template, puis retirez vous-même les éventuelles entrées orphelines du registre des entités. Faites cette opération avant d'ajouter Zendure Totals, ou renommez manuellement ses nouvelles entités une fois les anciens identifiants libérés.

Identifiants historiques concernés :

- `sensor.zendure_batterie_charge_totale`
- `sensor.zendure_puissance_entree_totale`
- `sensor.zendure_puissance_sortie_totale`
- `sensor.zendure_temps_restant_ui`

Cette migration est facultative : vous pouvez conserver vos capteurs Template et utiliser les nouveaux identifiants attribués par Home Assistant. La suppression ou le renommage d'une entité peut affecter ses réglages et son historique.
