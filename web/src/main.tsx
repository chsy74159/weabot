import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import { ErrorBoundary } from './components/ErrorBoundary';
import './index.css';

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ErrorBoundary fullScreen fallbackTitle="Weabot 2.0 控制台遇到渲染异常">
      <App />
    </ErrorBoundary>
  </React.StrictMode>,
);
