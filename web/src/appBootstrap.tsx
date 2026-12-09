import React from "react";
import ReactDOM from "react-dom/client";

import App from "./App";
import "./styles.css";

export function renderApplication(lineAccountLinkInitialError: string | null = null): void {
  ReactDOM.createRoot(document.getElementById("root")!).render(
    <React.StrictMode>
      <App lineAccountLinkInitialError={lineAccountLinkInitialError} />
    </React.StrictMode>,
  );
}
