import { PlantFinder } from "./plant-finder";
import styles from "./plant-finder.module.css";

export function SiteClose() {
    return (
        <section className={styles.close}>
            <PlantFinder />
        </section>
    );
}
